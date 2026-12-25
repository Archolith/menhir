"""Per-class field tables for the non-Rust polyglot languages.

Part of menhir.infrastructure.polyglot_treesitter; re-exported by that facade.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING

from menhir.infrastructure.polyglot_treesitter_core import (
    _C_CPP_LANGS,
    _TS_JS_LANGS,
    _child_text_by_field,
    _first_child_of_types,
    _node_text,
)
from menhir.infrastructure.polyglot_treesitter_rust_types import rust_type_path

if TYPE_CHECKING:
    from tree_sitter import Node

_KOTLIN_TYPE_NODES = (
    "user_type", "nullable_type", "function_type", "parenthesized_type", "dynamic_type",
)
_CLASS_NODES = frozenset({
    "class_declaration", "class", "record_declaration", "object_declaration",
    "class_specifier", "struct_specifier", "type_spec", "struct_item",
})


def class_fields_of(node: Node, data: bytes, lang: str) -> dict[str, str] | None:
    """Field name -> written type text of one class-like declaration, else None."""
    if lang in _TS_JS_LANGS:
        return _ts_class_fields(node, data)
    if lang == "java":
        return _java_class_fields(node, data)
    if lang == "kotlin":
        return _kotlin_class_fields(node, data)
    if lang in _C_CPP_LANGS:
        return _c_class_fields(node, data)
    if lang == "go":
        return _go_class_fields(node, data)
    if lang == "rust":
        return _rust_class_fields(node, data)
    return None


def class_field_table(root: Node, data: bytes, lang: str) -> dict[str, dict[str, str]]:
    """Class name -> fields for every named class in the file."""
    table: dict[str, dict[str, str]] = {}
    duplicated: set[str] = set()
    for node in _iter_nodes(root):
        if node.type not in _CLASS_NODES:
            continue
        name = _class_name(node, data, lang)
        if not name:
            continue
        fields = class_fields_of(node, data, lang)
        if fields is None:
            continue
        if name in table:
            duplicated.add(name)
            for field in fields:
                table[name].setdefault(field, "")
        else:
            table[name] = dict(fields)
    for name in duplicated:
        for field in table[name]:
            table[name][field] = ""
    return table


def _iter_nodes(root: Node) -> Iterator[Node]:
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(node.named_children)


def _record(
    fields: dict[str, str], clashes: set[str], name: str, typ: str
) -> None:
    if not name:
        return
    if name in fields and fields[name] != typ:
        clashes.add(name)
    fields[name] = typ


def _finish(fields: dict[str, str], clashes: set[str]) -> dict[str, str]:
    for name in clashes:
        fields[name] = ""
    return fields


def _text(node: Node | None, data: bytes) -> str:
    return _node_text(node, data).strip() if node is not None else ""


def _field_name_of(node: Node, data: bytes, types: tuple[str, ...]) -> str:
    """The `name` field of *node* when its type is one of *types*, else `""`."""
    return _child_text_by_field(node, "name", data) if node.type in types else ""


def _kotlin_class_name(node: Node, data: bytes) -> str:
    """The written name of a Kotlin class or object declaration, else `""`."""
    if node.type not in ("class_declaration", "object_declaration"):
        return ""
    ident = _first_child_of_types(node, ("type_identifier", "simple_identifier"))
    return _text(ident, data)


def _c_class_name(node: Node, data: bytes) -> str:
    """The unqualified name of a C/C++ class or struct declaration, else `""`."""
    if node.type not in ("class_specifier", "struct_specifier"):
        return ""
    return _child_text_by_field(node, "name", data).rsplit("::", 1)[-1].strip()


def _class_name(node: Node, data: bytes, lang: str) -> str:
    if lang in _TS_JS_LANGS:
        return _field_name_of(node, data, ("class_declaration", "class"))
    if lang == "java":
        return _field_name_of(node, data, ("class_declaration", "record_declaration"))
    if lang == "kotlin":
        return _kotlin_class_name(node, data)
    if lang in _C_CPP_LANGS:
        return _c_class_name(node, data)
    if lang == "go":
        return _field_name_of(node, data, ("type_spec",))
    if lang == "rust":
        return _field_name_of(node, data, ("struct_item",))
    return ""


# --- TypeScript / JavaScript ---------------------------------------------------------------

def _ts_type_text(node: Node, data: bytes) -> str:
    raw = _text(node.child_by_field_name("type"), data)
    return raw[1:].strip() if raw.startswith(":") else raw


def _ts_parameter_property(node: Node) -> bool:
    return node.type in ("required_parameter", "optional_parameter") and any(
        child.type in ("accessibility_modifier", "readonly") for child in node.children
    )


def _ts_class_fields(node: Node, data: bytes) -> dict[str, str] | None:
    if node.type not in ("class_declaration", "class"):
        return None
    body = node.child_by_field_name("body") or _first_child_of_types(node, ("class_body",))
    fields: dict[str, str] = {}
    clashes: set[str] = set()
    for child in body.children if body is not None else ():
        if child.type in ("public_field_definition", "field_definition"):
            name_node = (
                child.child_by_field_name("name")
                or child.child_by_field_name("property")
            )
            _record(fields, clashes, _text(name_node, data), _ts_type_text(child, data))
        elif child.type == "method_definition":
            _record_ts_constructor_properties(child, data, fields, clashes)
    return _finish(fields, clashes)


def _record_ts_constructor_properties(
    node: Node, data: bytes, fields: dict[str, str], clashes: set[str]
) -> None:
    if _child_text_by_field(node, "name", data) != "constructor":
        return
    params = node.child_by_field_name("parameters")
    for param in params.children if params is not None else ():
        if not _ts_parameter_property(param):
            continue
        pattern = param.child_by_field_name("pattern")
        if pattern is not None and pattern.type == "identifier":
            _record(fields, clashes, _text(pattern, data), _ts_type_text(param, data))


# --- Java ----------------------------------------------------------------------------------

def _java_class_fields(node: Node, data: bytes) -> dict[str, str] | None:
    if node.type == "record_declaration":
        fields: dict[str, str] = {}
        clashes: set[str] = set()
        params = node.child_by_field_name("parameters")
        for child in params.children if params is not None else ():
            if child.type == "formal_parameter":
                _record(
                    fields,
                    clashes,
                    _child_text_by_field(child, "name", data),
                    _text(child.child_by_field_name("type"), data)
                    + _text(child.child_by_field_name("dimensions"), data),
                )
        _collect_java_fields(node.child_by_field_name("body"), data, fields, clashes)
        return _finish(fields, clashes)
    if node.type == "class_declaration":
        fields: dict[str, str] = {}
        clashes: set[str] = set()
        _collect_java_fields(node.child_by_field_name("body"), data, fields, clashes)
        return _finish(fields, clashes)
    if (
        node.type == "class_body"
        and node.parent is not None
        and node.parent.type == "object_creation_expression"
    ):
        fields: dict[str, str] = {}
        clashes: set[str] = set()
        _collect_java_fields(node, data, fields, clashes)
        return _finish(fields, clashes)
    return None


def _collect_java_fields(
    body: Node | None, data: bytes, fields: dict[str, str], clashes: set[str]
) -> None:
    for child in body.children if body is not None else ():
        if child.type != "field_declaration":
            continue
        typ = _text(child.child_by_field_name("type"), data)
        for declarator in child.children_by_field_name("declarator"):
            name = _child_text_by_field(declarator, "name", data)
            array = declarator.child_by_field_name("dimensions")  # the older form `T xs[]`
            _record(fields, clashes, name, typ + _text(array, data))


# --- Kotlin --------------------------------------------------------------------------------

def _kotlin_field_parameter(node: Node) -> bool:
    return node.type == "class_parameter" and any(
        child.type == "binding_pattern_kind" for child in node.children
    )


def _record_kotlin_declaration(
    node: Node, data: bytes, fields: dict[str, str], clashes: set[str]
) -> None:
    ident = _first_child_of_types(node, ("simple_identifier",))
    type_node = _first_child_of_types(node, _KOTLIN_TYPE_NODES)
    modifiers = _text(_first_child_of_types(node, ("modifiers",)), data).split()
    typ = "" if "vararg" in modifiers else _text(type_node, data)  # `vararg xs: T` is an array
    _record(fields, clashes, _text(ident, data), typ)


def _is_kotlin_anonymous_class(node: Node) -> bool:
    """A Kotlin object literal, or the class body directly inside one."""
    if node.type == "object_literal":
        return True
    parent = node.parent
    return node.type == "class_body" and parent is not None and parent.type == "object_literal"


def _kotlin_anonymous_class_fields(node: Node, data: bytes) -> dict[str, str]:
    """The fields of a Kotlin object literal, or of the class body it directly contains."""
    fields: dict[str, str] = {}
    clashes: set[str] = set()
    if node.type == "object_literal":
        for child in node.children:
            if child.type == "class_body":
                _collect_kotlin_body(child, data, fields, clashes)
    else:
        _collect_kotlin_body(node, data, fields, clashes)
    return _finish(fields, clashes)


def _collect_kotlin_constructor(
    node: Node, data: bytes, fields: dict[str, str], clashes: set[str]
) -> None:
    """The fields a Kotlin primary constructor declares through its `val`/`var` parameters."""
    for param in node.children:
        if _kotlin_field_parameter(param):
            _record_kotlin_declaration(param, data, fields, clashes)


def _kotlin_class_fields(node: Node, data: bytes) -> dict[str, str] | None:
    if _is_kotlin_anonymous_class(node):
        return _kotlin_anonymous_class_fields(node, data)
    if node.type not in ("class_declaration", "object_declaration"):
        return None
    fields: dict[str, str] = {}
    clashes: set[str] = set()
    for child in node.children:
        if child.type == "primary_constructor":
            _collect_kotlin_constructor(child, data, fields, clashes)
        elif child.type == "class_body":
            _collect_kotlin_body(child, data, fields, clashes)
    return _finish(fields, clashes)


def _collect_kotlin_body(
    body: Node, data: bytes, fields: dict[str, str], clashes: set[str]
) -> None:
    for child in body.children:
        if child.type != "property_declaration":
            continue
        for decl in child.children:
            if decl.type == "variable_declaration":
                _record_kotlin_declaration(decl, data, fields, clashes)
            elif decl.type == "multi_variable_declaration":
                for part in decl.children:
                    if part.type == "variable_declaration":
                        _record_kotlin_declaration(part, data, fields, clashes)


# --- C / C++ -------------------------------------------------------------------------------

def _c_class_fields(node: Node, data: bytes) -> dict[str, str] | None:
    if node.type not in ("class_specifier", "struct_specifier"):
        return None
    body = node.child_by_field_name("body")
    if body is None:
        return None
    fields: dict[str, str] = {}
    clashes: set[str] = set()
    for child in body.children:
        if child.type != "field_declaration":
            continue
        typ = _text(child.child_by_field_name("type"), data)
        for declarator in child.children_by_field_name("declarator"):
            _record(fields, clashes, _c_field_name(declarator, data), typ)
    return _finish(fields, clashes)


def _contains_pointer(node: Node) -> bool:
    stack = [node]
    while stack:
        cur = stack.pop()
        if cur.type == "pointer_declarator":
            return True
        if cur.type in ("field_identifier", "identifier"):
            continue
        stack.extend(cur.named_children)
    return False


def _c_inner_declarator(node: Node) -> Node | None:
    inner = node.child_by_field_name("declarator")
    if inner is not None:
        return inner
    return node.named_children[0] if node.named_children else None


def _c_field_name(declarator: Node, data: bytes) -> str:
    cur: Node | None = declarator
    while cur is not None:
        if cur.type in ("field_identifier", "identifier"):
            return _node_text(cur, data).strip()
        if cur.type == "function_declarator":
            inner = cur.child_by_field_name("declarator")
            if inner is None or not _contains_pointer(inner):
                return ""
        cur = _c_inner_declarator(cur)
    return ""


# --- Go ------------------------------------------------------------------------------------

def _go_class_fields(node: Node, data: bytes) -> dict[str, str] | None:
    if node.type != "type_spec":
        return None
    type_node = node.child_by_field_name("type")
    if type_node is None or type_node.type != "struct_type":
        return None
    fields: dict[str, str] = {}
    clashes: set[str] = set()
    for list_node in type_node.children:
        if list_node.type == "field_declaration_list":
            _collect_go_fields(list_node, data, fields, clashes)
    return _finish(fields, clashes)


def _collect_go_fields(
    list_node: Node, data: bytes, fields: dict[str, str], clashes: set[str]
) -> None:
    for decl in list_node.children:
        if decl.type != "field_declaration":
            continue
        type_node = decl.child_by_field_name("type")
        typ = _text(type_node, data)
        names = [
            _node_text(name, data).strip()
            for name in decl.children_by_field_name("name")
        ]
        if names:
            for name in names:
                _record(fields, clashes, name, typ)
            continue
        if typ and any(child.type == "*" for child in decl.children):
            typ = "*" + typ
        _record(fields, clashes, _go_type_leaf(type_node, data), typ)


def _go_type_leaf(node: Node | None, data: bytes) -> str:
    cur = node
    while cur is not None:
        if cur.type in ("type_identifier", "identifier"):
            return _node_text(cur, data).strip()
        if cur.type == "qualified_type":
            cur = cur.child_by_field_name("name")
            continue
        if cur.type in ("pointer_type", "generic_type"):
            nxt = cur.child_by_field_name("type") or cur.child_by_field_name("element")
            if nxt is None and cur.named_children:
                nxt = cur.named_children[0]
            cur = nxt
            continue
        return ""
    return ""


# --- Rust ----------------------------------------------------------------------------------

def _rust_class_fields(node: Node, data: bytes) -> dict[str, str] | None:
    if node.type != "struct_item":
        return None
    fields: dict[str, str] = {}
    clashes: set[str] = set()
    body = node.child_by_field_name("body")
    parameters = _rust_type_parameters(node, data)
    for child in body.children if body is not None else ():
        if child.type == "field_declaration":
            typ = _text(child.child_by_field_name("type"), data)
            typ = "" if rust_type_path(typ) in parameters else typ
            _record(fields, clashes, _child_text_by_field(child, "name", data), typ)
    return _finish(fields, clashes)


def _rust_type_parameters(node: Node, data: bytes) -> set[str]:
    """The type parameters a struct declares: a field of such a type names no known type."""
    params = node.child_by_field_name("type_parameters")
    names: set[str] = set()
    for child in params.named_children if params is not None else ():
        ident = child if child.type == "type_identifier" else _first_child_of_types(child, ("type_identifier",))
        names |= {_text(ident, data)} - {""}
    return names
