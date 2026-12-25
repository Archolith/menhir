"""File-level variable types for the polyglot Tree-sitter walkers."""

from __future__ import annotations

from collections.abc import Container, Iterable
from typing import TYPE_CHECKING

from menhir.infrastructure.polyglot_treesitter_core import (
    _C_CPP_LANGS,
    _TS_JS_LANGS,
    _child_text_by_field,
    _first_child_of_types,
)
from menhir.infrastructure.polyglot_treesitter_scope import (
    _c_decl_names,
    _c_declarators,
    _c_is_function_decl,
    _kotlin_variable_bindings,
    _named_children,
    _sset,
    _text,
    _ts_pattern_names,
    make_binding,
    ts_known_class,
    ts_variable_binding,
)

if TYPE_CHECKING:
    from tree_sitter import Node

def file_variable_types(root: Node, data: bytes, lang: str, classes: Container[str] = ()) -> dict[str, str]:
    """Written types of file-level variables only; a clash drops the name.

    *classes* are the names a TS/JS file may create an instance of with `new`.
    """
    if lang == "go":
        return _go_file_vars(root, data)
    if lang in _TS_JS_LANGS:
        return _ts_file_vars(root, data, lang, classes)
    if lang in _C_CPP_LANGS:
        return _c_file_vars(root, data, lang)
    if lang == "kotlin":
        return _kotlin_file_vars(root, data)
    return _rust_file_vars(root, data) if lang == "rust" else {}
def _var_table(pairs: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Written types; names with none are omitted and conflicting types are dropped."""
    types: dict[str, str] = {}
    dropped: set[str] = set()
    for name, typ in pairs:
        if not name or name == "_" or not typ or name in dropped:
            continue
        if name not in types:
            types[name] = typ
        elif types[name] != typ:
            types.pop(name)
            dropped.add(name)
    return types
def _go_specs(decl: Node) -> Iterable[Node]:
    for child in _named_children(decl):
        if child.type in ("var_spec", "const_spec"):
            yield child
        elif child.type in ("var_spec_list", "const_spec_list"):
            yield from (spec for spec in _named_children(child) if spec.type in ("var_spec", "const_spec"))
def _go_file_vars(root: Node, data: bytes) -> dict[str, str]:
    return _var_table((_text(c, data), make_binding(_child_text_by_field(spec, "type", data), "go").type)
                      for child in _named_children(root) if child.type in ("var_declaration", "const_declaration")
                      for spec in _go_specs(child)
                      for c in spec.children if c.type == "identifier")
def _ts_file_vars(root: Node, data: bytes, lang: str, classes: Container[str]) -> dict[str, str]:
    def declarators() -> Iterable[Node]:
        for child in _named_children(root):
            decls = [child] if child.type in ("lexical_declaration", "variable_declaration") else []
            if child.type == "export_statement":
                decls = [c for c in _named_children(child) if c.type in ("lexical_declaration", "variable_declaration")]
            for decl in decls:
                for vd in _named_children(decl):
                    if vd.type == "variable_declarator":
                        yield vd
    def entries() -> Iterable[tuple[str, str]]:
        for vd in declarators():
            binding = ts_variable_binding(vd, data, lang)
            typ = "" if binding.made and not ts_known_class(binding.type, classes) else binding.type
            for name in _ts_pattern_names(vd.child_by_field_name("name"), data):
                yield name, typ
    return _var_table(entries())
_C_FILE_VAR_CONTAINERS = _sset("declaration_list namespace_definition linkage_specification")
def _c_file_var_declarations(node: Node) -> Iterable[Node]:
    for child in _named_children(node):
        if child.type == "declaration":
            yield child
        elif child.type in _C_FILE_VAR_CONTAINERS or child.type.startswith("preproc_"):
            yield from _c_file_var_declarations(child)
def _c_file_vars(root: Node, data: bytes, lang: str) -> dict[str, str]:
    return _var_table((name, make_binding(_child_text_by_field(child, "type", data), lang).type)
                      for child in _c_file_var_declarations(root)
                      for decl in _c_declarators(child) if not _c_is_function_decl(decl)
                      for name in _c_decl_names(decl, data))
def _kotlin_file_vars(root: Node, data: bytes) -> dict[str, str]:
    return _var_table((name, binding.type)
                      for child in _named_children(root) if child.type == "property_declaration"
                      for variable in (_first_child_of_types(child, ("variable_declaration",)),) if variable is not None
                      for name, binding in _kotlin_variable_bindings(variable, data))
def _rust_file_vars(root: Node, data: bytes) -> dict[str, str]:
    def entries() -> Iterable[tuple[str, str]]:
        for child in _named_children(root):
            if child.type in ("static_item", "const_item"):
                name_node = child.child_by_field_name("name") or _first_child_of_types(child, ("identifier",))
                name = _text(name_node, data)
                yield (name.removeprefix("r#"),
                       make_binding(_child_text_by_field(child, "type", data), "rust").type)
    return _var_table(entries())
