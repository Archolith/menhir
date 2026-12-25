"""Lexical scopes and declaration bindings for the polyglot Tree-sitter walkers.

Internal to menhir.infrastructure; not re-exported by any facade.
"""

from __future__ import annotations

import re
from collections.abc import Container, Iterable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from menhir.infrastructure.polyglot_treesitter_bindings import FileImports, ImportTarget
from menhir.infrastructure.polyglot_treesitter_core import (
    _C_CPP_LANGS, _TS_JS_LANGS, _child_text_by_field, _first_child_of_types, _node_text,
)
from menhir.infrastructure.polyglot_treesitter_resolve import _decl_name, _type_name
from menhir.infrastructure.polyglot_treesitter_rust_types import rust_type_path
from menhir.infrastructure.polyglot_treesitter_type_text import ts_class_name

if TYPE_CHECKING:
    from tree_sitter import Node

@dataclass(frozen=True)
class Binding:
    """One name visible inside a frame."""

    type: str = ""
    pointee: str = ""
    invokable: bool = True
    targets: frozenset[ImportTarget] = frozenset()
    file: str = ""
    local_fn: bool = False  # names a function defined in this file
    made: bool = False  # the type is the class of an untyped `const x = new C()`
Frame = dict[str, Binding]
Frames = tuple[Frame, ...]
Bindings = list[tuple[str, Binding]]
Hoisted = list[tuple["Node", str, Binding]]

def lookup(frames: Frames, name: str) -> Binding | None:
    """The innermost binding of *name*, or None."""
    for frame in reversed(frames):
        if name in frame:
            return frame[name]
    return None

_GO_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_CPP_SMART_POINTER = re.compile(r"^(?:(?:const|volatile|mutable|static)\s+)*(?:std::)?(?:unique_ptr|shared_ptr)\s*<")
_CPP_UNKNOWN = re.compile(r"\b(?:auto|decltype)\b")
def _go_type_name(text: str) -> str:
    """`*hybrid.Searcher` -> `hybrid.Searcher`: Go keeps the type's package qualifier."""
    raw = text.strip().lstrip("*&").strip()
    while raw.startswith("[]"):
        raw = raw[2:].strip()
    match = _GO_TYPE_NAME.match(raw)
    return match.group(0) if match else ""
def _cpp_pointee(written: str) -> str:
    """`std::unique_ptr<T>` -> `T`; only when the smart pointer is the outermost type."""
    text = written.strip()
    match = _CPP_SMART_POINTER.match(text)
    if match is None:
        return ""
    start = match.end() - 1
    depth = 0
    for index in range(start, len(text)):
        if text[index] == "<":
            depth += 1
        elif text[index] == ">" and depth:
            depth -= 1
            if depth == 0:
                return _type_name(text[start + 1 : index])
    return ""

def make_binding(written: str, lang: str) -> Binding:
    """Turn a raw written type text into a binding; empty text is declared-unknown."""
    raw = written.strip()
    if not raw:
        return Binding()
    if lang == "go":
        return Binding(type=_go_type_name(raw))
    if lang in _C_CPP_LANGS:
        if _CPP_UNKNOWN.search(raw):
            return Binding()
        pointee = _cpp_pointee(raw)
        return Binding(pointee=pointee) if pointee else Binding(type=_type_name(raw))
    if lang == "java":
        return Binding() if raw == "var" or raw.endswith("]") else Binding(type=_type_name(raw))
    if lang == "kotlin":
        if "->" in raw:
            return Binding()
        name = _type_name(raw)
        return Binding(type=name, invokable=not name)
    if lang in _TS_JS_LANGS:
        return Binding() if raw in ("let", "const", "var") else Binding(type=ts_class_name(raw))
    if lang == "rust":
        return Binding(type=rust_type_path(raw))
    return Binding(type=_type_name(raw))


def _named_children(node: Node) -> list[Node]:
    return list(node.named_children)
def _field_children(node: Node, field: str) -> list[Node]:
    return list(node.children_by_field_name(field))
def _text(node: Node | None, data: bytes) -> str:
    return _node_text(node, data).strip() if node is not None else ""
def _same_node(left: Node | None, right: Node | None) -> bool:
    if left is None or right is None:
        return left is right
    return left is right or (left.type == right.type and left.start_byte == right.start_byte
                             and left.end_byte == right.end_byte)
def _one(name: str, binding: Binding) -> Bindings:
    return [(name, binding)] if name and name != "_" else []
def _many(names: Iterable[str], binding: Binding) -> Bindings:
    return [(name, binding) for name in names if name and name != "_"]
def _first_type(node: Node, data: bytes, *types: str) -> str:
    found = next((c for c in _named_children(node) if c.type in types or c.type.endswith("_type")), None)
    return _text(found, data)
def _sset(names: str) -> frozenset[str]:
    return frozenset(names.split())

_GO_FUNCTIONS = _sset("function_declaration method_declaration func_literal")
_GO_PARAMS = _sset("parameter_declaration variadic_parameter_declaration")
_KOTLIN_FUNCTIONS = _sset("function_declaration secondary_constructor anonymous_function")
_TS_FUNCTIONS = _sset("function_declaration generator_function_declaration function_expression arrow_function method_definition function generator_function")
_TS_FUNCTION_VALUES = _sset("arrow_function function_expression function")
_GO_SCOPE = _GO_FUNCTIONS | _sset("block if_statement for_statement expression_switch_statement type_switch_statement select_statement expression_case type_case default_case communication_case")
_JAVA_SCOPE = _sset("method_declaration constructor_declaration lambda_expression block constructor_body if_statement for_statement enhanced_for_statement while_statement do_statement switch_expression switch_statement switch_block switch_rule switch_block_statement_group try_statement try_with_resources_statement catch_clause")
_KOTLIN_SCOPE = _KOTLIN_FUNCTIONS | _sset("lambda_literal function_body control_structure_body statements class_body if_expression for_statement while_statement do_while_statement when_expression when_entry try_expression catch_block finally_block")
_TS_SCOPE = _TS_FUNCTIONS | _sset("statement_block class_static_block if_statement for_statement for_in_statement while_statement do_statement switch_statement switch_body switch_case switch_default try_statement catch_clause with_statement")
_TS_HOIST_BLOCKS = _sset("statement_block class_static_block switch_body for_statement")
_TS_DECLARED_TYPES = _sset("identifier object_pattern array_pattern variable_declarator")
_C_SCOPE = _sset("function_definition lambda_expression compound_statement if_statement for_statement for_range_loop while_statement do_statement switch_statement case_statement try_statement catch_clause")
_RUST_SCOPE = _sset("function_item closure_expression block unsafe_block async_block if_expression for_expression while_expression loop_expression match_expression match_arm")

def opens_scope(node: Node, lang: str) -> bool:
    """Whether *node* gets its own frame."""
    if lang in _TS_JS_LANGS:
        return node.type in _TS_SCOPE
    if lang in _C_CPP_LANGS:
        return node.type in _C_SCOPE
    table = {"go": _GO_SCOPE, "java": _JAVA_SCOPE, "kotlin": _KOTLIN_SCOPE, "rust": _RUST_SCOPE}
    return node.type in table.get(lang, ())

def resets_scope(node: Node, lang: str) -> bool:
    """Whether entering *node* drops all enclosing frames (no capture)."""
    if lang == "rust":
        return node.type == "function_item"
    return lang in _C_CPP_LANGS and node.type in ("class_specifier", "struct_specifier")

_KOTLIN_MEMBER_SCOPES = _sset(
    "lambda_literal anonymous_function object_literal class_body class_declaration "
    "object_declaration companion_object"
)


def kotlin_package_call(node: Node) -> bool:
    """Whether a Kotlin call may name a function of another file of the same package.

    Only a call of a top-level function that declares no receiver can: a call inside
    a class, object, lambda, anonymous or local function may name a receiver's member first.
    """
    current = node.parent
    while current is not None:
        kind = current.type
        if kind in _KOTLIN_MEMBER_SCOPES:
            return False
        if kind == "function_declaration":
            outer = current.parent
            if outer is None or outer.type != "source_file":
                return False
            return current.child_by_field_name("receiver") is None
        current = current.parent
    return False

def parameter_bindings(node: Node, data: bytes, lang: str) -> list[tuple[str, Binding]]:
    """Names declared by a function-like node's own parameter list."""
    if lang == "go":
        return _go_parameters(node, data)
    if lang == "java":
        return _java_parameters(node, data)
    if lang == "kotlin":
        return _kotlin_parameters(node, data)
    if lang in _TS_JS_LANGS:
        return _ts_parameters(node, data, lang)
    if lang in _C_CPP_LANGS:
        return _c_parameters(node, data, lang)
    return _rust_parameters(node, data) if lang == "rust" else []
def _go_names(node: Node | None, data: bytes) -> list[str]:
    if node is None:
        return []
    if node.type == "expression_list":
        return [_text(c, data) for c in _named_children(node) if c.type == "identifier"]
    return [_text(node, data)] if node.type == "identifier" else []
def _go_param_list(node: Node | None, data: bytes) -> Bindings:
    if node is None or node.type != "parameter_list":
        return []
    return [entry for child in _named_children(node) if child.type in _GO_PARAMS
            for entry in _many((_text(c, data) for c in child.children if c.type == "identifier"), make_binding(_child_text_by_field(child, "type", data), "go"))]
def _go_parameters(node: Node, data: bytes) -> Bindings:
    if node.type not in _GO_FUNCTIONS:
        return []
    return _go_param_list(node.child_by_field_name("parameters"), data) + _go_param_list(node.child_by_field_name("result"), data)
def _java_type_text(node: Node, data: bytes) -> str:
    typed = node.child_by_field_name("type")
    return _text(typed, data) if typed is not None else _first_type(node, data, "type_identifier", "scoped_type_identifier", "generic_type", "array_type")
def _java_typed(typed: Node, named: Node, data: bytes) -> Binding:
    """The binding of a declared name; the older form `T xs[]` is an array, like `T[] xs`."""
    return Binding() if named.child_by_field_name("dimensions") is not None else make_binding(_java_type_text(typed, data), "java")
def _java_param_entries(node: Node, data: bytes) -> Bindings:
    if node.type == "formal_parameter":
        return _one(_text(node.child_by_field_name("name"), data), _java_typed(node, node, data))
    if node.type == "spread_parameter":
        return _many((_text(d.child_by_field_name("name"), data) for d in _named_children(node) if d.type == "variable_declarator"), Binding())
    return []
def _java_formal_params(node: Node, data: bytes) -> Bindings:
    return [e for child in _named_children(node) for e in _java_param_entries(child, data)]
def _java_parameters(node: Node, data: bytes) -> Bindings:
    if node.type == "lambda_expression":
        params = node.child_by_field_name("parameters")
        if params is None:
            return []
        if params.type == "identifier":
            return _one(_text(params, data), Binding())
        if params.type == "inferred_parameters":
            return _many((_text(c, data) for c in _named_children(params) if c.type == "identifier"), Binding())
        return _java_formal_params(params, data) if params.type in ("formal_parameters", "formal_parameter") else []
    if node.type in ("method_declaration", "constructor_declaration"):
        params = node.child_by_field_name("parameters")
        return _java_formal_params(params, data) if params is not None else []
    return []
def _kotlin_type_text(node: Node, data: bytes) -> str:
    return _first_type(node, data, "type_identifier", "dynamic")
def _kotlin_ident(node: Node, data: bytes) -> str:
    return _text(_first_child_of_types(node, ("simple_identifier",)), data)
def _kotlin_variable_bindings(node: Node, data: bytes) -> Bindings:
    if node.type == "simple_identifier":
        return _one(_text(node, data), Binding())
    if node.type in ("variable_declaration", "parameter"):
        multi = _first_child_of_types(node, ("multi_variable_declaration",))
        if multi is not None:
            return _kotlin_variable_bindings(multi, data)
        return _one(_kotlin_ident(node, data), make_binding(_kotlin_type_text(node, data), "kotlin"))
    if node.type in ("multi_variable_declaration", "ERROR"):
        return [e for child in _named_children(node) if child.type in ("variable_declaration", "simple_identifier", "multi_variable_declaration", "parameter") for e in _kotlin_variable_bindings(child, data)]
    return []
def _kotlin_function_parameters(params: Node | None, data: bytes) -> Bindings:
    """A function's parameters; a `vararg` one, marked by the node before it, is an array."""
    out: Bindings = []
    vararg = False
    for child in _named_children(params) if params is not None else ():
        if child.type in ("parameter", "variable_declaration", "multi_variable_declaration"):
            entries = _kotlin_variable_bindings(child, data)
            out += [(name, Binding(invokable=False)) for name, _ in entries] if vararg else entries
        vararg = child.type == "parameter_modifiers" and "vararg" in _text(child, data).split()
    return out
def _kotlin_parameters(node: Node, data: bytes) -> Bindings:
    if node.type in _KOTLIN_FUNCTIONS:
        return _kotlin_function_parameters(_first_child_of_types(node, ("function_value_parameters",)), data)
    if node.type != "lambda_literal":
        return []
    params = _first_child_of_types(node, ("lambda_parameters",))
    if params is None:
        return [("it", Binding())]
    return [e for child in _named_children(params) if child.type in ("variable_declaration", "multi_variable_declaration", "parameter", "ERROR") for e in _kotlin_variable_bindings(child, data)]

def _ts_type_raw(node: Node, data: bytes) -> str:
    typed = node.child_by_field_name("type") or _first_child_of_types(node, ("type_annotation",))
    if typed is None:
        return ""
    if typed.type == "type_annotation":
        named = _named_children(typed)
        if not named:
            return ""
        typed = named[-1]
    return _text(typed, data)
def _ts_pattern_names(node: Node | None, data: bytes) -> list[str]:
    if node is None:
        return []
    kind = node.type
    if kind in ("identifier", "shorthand_property_identifier_pattern", "shorthand_property_identifier"):
        return [_text(node, data)]
    if kind in ("rest_pattern", "object_pattern", "array_pattern"):
        return [n for child in _named_children(node) for n in _ts_pattern_names(child, data)]
    if kind in ("assignment_pattern", "object_assignment_pattern"):
        named = _named_children(node)
        return _ts_pattern_names(node.child_by_field_name("left") or (named[0] if named else None), data)
    if kind == "pair_pattern":
        named = _named_children(node)
        return _ts_pattern_names(node.child_by_field_name("value") or (named[-1] if named else None), data)
    if kind in ("required_parameter", "optional_parameter"):
        return _ts_pattern_names(node.child_by_field_name("pattern"), data)
    return []
def _ts_pattern_binding(pattern: Node | None, raw: str, lang: str) -> Binding:
    """A written type applies only to a plain identifier pattern."""
    if raw and pattern is not None and pattern.type == "identifier":
        return make_binding(raw, lang)
    return Binding()
def ts_new_class(node: Node, data: bytes) -> str:
    """The class `new C()` names when it is the whole value of *node*, else `""`."""
    value = node.child_by_field_name("value")
    made = value.child_by_field_name("constructor") if value is not None and value.type == "new_expression" else None
    return ts_class_name(_text(made, data))
def ts_variable_binding(node: Node, data: bytes, lang: str) -> Binding:
    """A declarator's written type; an untyped `const x = new C()` has the class it creates."""
    name_node = node.child_by_field_name("name")
    if name_node is None or name_node.type != "identifier":
        return Binding()
    raw = _ts_type_raw(node, data)
    if raw:
        return make_binding(raw, lang)
    parent = node.parent
    if parent is None or _child_text_by_field(parent, "kind", data) != "const":
        return Binding()
    made = ts_new_class(node, data)
    return Binding(type=made, made=True) if made else Binding()
def ts_file_classes(root: Node, data: bytes, bound: FileImports) -> frozenset[str]:
    """The names a TS/JS file may create with `new`: its imports and its top-level classes."""
    declared = [c for child in root.children for c in (child.children if child.type == "export_statement" else (child,))]
    own = {_child_text_by_field(c, "name", data) for c in declared if c.type == "class_declaration"}
    return frozenset(own | set(bound.names.get((), {}))) - {""}
def ts_known_class(name: str, classes: Container[str]) -> bool:
    """Whether the first part of *name* is in *classes*: a file's imports and top-level classes."""
    return name.split(".", 1)[0] in classes
def _ts_param_entries(node: Node, data: bytes, lang: str) -> Bindings:
    wrapped = node.type in ("required_parameter", "optional_parameter")
    pattern = node.child_by_field_name("pattern") if wrapped else node
    raw = _ts_type_raw(node, data) if wrapped else ""
    return _many(_ts_pattern_names(pattern, data), _ts_pattern_binding(pattern, raw, lang))
def _ts_formal_params(params: Node, data: bytes, lang: str) -> Bindings:
    return [e for child in _named_children(params) for e in _ts_param_entries(child, data, lang)]
def _ts_parameters(node: Node, data: bytes, lang: str) -> Bindings:
    if node.type == "arrow_function":
        params = node.child_by_field_name("parameters")
        if params is not None:
            return _ts_formal_params(params, data, lang)
        param = node.child_by_field_name("parameter")
        return _ts_param_entries(param, data, lang) if param is not None else []
    if node.type not in _TS_FUNCTIONS:
        return []
    params = node.child_by_field_name("parameters")
    return _ts_formal_params(params, data, lang) if params is not None else []

_C_DECLARATORS = _sset("identifier field_identifier pointer_declarator reference_declarator array_declarator function_declarator init_declarator parenthesized_declarator structured_binding_declarator attributed_declarator")
_C_PARAM_TYPES = _sset("parameter_declaration optional_parameter_declaration variadic_parameter_declaration")
def _c_child_decl(node: Node) -> Node | None:
    nxt = node.child_by_field_name("declarator")
    return nxt if nxt is not None else next((c for c in _named_children(node) if c.type in _C_DECLARATORS), None)
def _c_own_parameters(decl: Node | None) -> Node | None:
    cur = decl
    for _ in range(20):
        if cur is None:
            return None
        if cur.type == "function_declarator":
            return cur.child_by_field_name("parameters")
        cur = _c_child_decl(cur)
    return None
def _c_declarators(node: Node) -> list[Node]:
    return _field_children(node, "declarator") or [c for c in _named_children(node) if c.type in _C_DECLARATORS]
def _c_structured_names(node: Node, data: bytes) -> list[str]:
    return [name for child in _named_children(node) for name in ([_text(child, data)] if child.type in ("identifier", "field_identifier") else _c_structured_names(child, data)) if name and name != "_"]
def _c_decl_names(decl: Node | None, data: bytes) -> list[str]:
    cur = decl
    for _ in range(20):
        if cur is None:
            return []
        if cur.type == "structured_binding_declarator":
            return _c_structured_names(cur, data)
        if cur.type == "function_declarator" or "declarator" in cur.type:
            inner = cur.child_by_field_name("declarator")
            if inner is not None:
                cur = inner
                continue
        break
    name = _decl_name(cur, data) if cur is not None else ""
    return [name] if name and name != "_" else []
def _c_param_list(node: Node | None, data: bytes, lang: str) -> Bindings:
    if node is None or node.type != "parameter_list":
        return []
    return [entry for param in _named_children(node) if param.type in _C_PARAM_TYPES for decl in _c_declarators(param) for entry in _many(_c_decl_names(decl, data), make_binding(_child_text_by_field(param, "type", data), lang))]
def _c_parameters(node: Node, data: bytes, lang: str) -> Bindings:
    if node.type == "lambda_expression":
        decl = node.child_by_field_name("declarator")
        return _c_param_list(decl.child_by_field_name("parameters") if decl is not None else None, data, lang)
    if node.type != "function_definition":
        return []
    return _c_param_list(_c_own_parameters(node.child_by_field_name("declarator")), data, lang)

_RUST_PATTERN_WRAPPERS = _sset("struct_pattern tuple_struct_pattern tuple_pattern or_pattern match_pattern slice_pattern reference_pattern mut_pattern ref_pattern")
_RUST_PATTERN_PATHS = _sset("scoped_identifier type_identifier scoped_type_identifier")
def _rust_binding_name(node: Node, data: bytes) -> str:
    """`r#type` -> `type`: the raw-identifier prefix is not part of the name."""
    return _text(node, data).removeprefix("r#")
def _rust_pattern_leaf_name(node: Node, data: bytes) -> str:
    """The binding a pattern leaf introduces; `_` and capitalised constants bind nothing."""
    name = _rust_binding_name(node, data)
    return name if name and name != "_" and not name[0].isupper() else ""
def _rust_field_pattern_child(node: Node) -> Node | None:
    """The pattern a `field_pattern` holds: `{ x: p }`, or the `{ x }` shorthand name."""
    child = node.child_by_field_name("pattern")
    return child if child is not None else _first_child_of_types(node, ("shorthand_field_identifier",))
def _rust_wrapped_patterns(node: Node) -> list[Node]:
    """The sub-patterns of a wrapper, minus the path and type children it may carry."""
    return [child for child in _named_children(node) if child.type not in _RUST_PATTERN_PATHS]
def _rust_pattern_children(node: Node) -> list[Node]:
    """The sub-patterns of *node* that can introduce bindings."""
    kind = node.type
    if kind == "field_pattern":
        child = _rust_field_pattern_child(node)
        return [child] if child is not None else []
    if kind == "match_pattern":
        child = node.child_by_field_name("pattern")
        return _rust_wrapped_patterns(node) if child is None else [child]
    if kind == "captured_pattern":
        return [child for child in _named_children(node) if child.type != "range_pattern"]
    if kind in _RUST_PATTERN_WRAPPERS or "pattern" in kind:
        return _rust_wrapped_patterns(node)
    return []
def _rust_pattern_names(node: Node | None, data: bytes, out: list[str]) -> None:
    """Append the names the Rust pattern *node* binds to *out*."""
    if node is None:
        return
    if node.type in ("identifier", "shorthand_field_identifier"):
        name = _rust_pattern_leaf_name(node, data)
        if name:
            out.append(name)
        return
    for child in _rust_pattern_children(node):
        _rust_pattern_names(child, data, out)
def _rust_flat_names(node: Node | None, data: bytes) -> list[str]:
    names: list[str] = []
    _rust_pattern_names(node, data, names)
    return list(dict.fromkeys(names))
def _rust_plain_name(node: Node | None, data: bytes) -> str:
    if node is None:
        return ""
    if node.type == "identifier":
        return _text(node, data).removeprefix("r#")
    if node.type in ("mut_pattern", "ref_pattern"):
        names = _rust_flat_names(node, data)
        return names[0] if len(names) == 1 else ""
    return ""
def _rust_pattern_bindings(pattern: Node | None, raw_type: str, data: bytes) -> Bindings:
    names, plain = _rust_flat_names(pattern, data), _rust_plain_name(pattern, data)
    typed = make_binding(raw_type, "rust") if raw_type and plain else Binding()
    return [(name, typed if name == plain else Binding()) for name in names if name and name != "_"]
def _rust_parameters(node: Node, data: bytes) -> Bindings:
    if node.type not in ("function_item", "closure_expression"):
        return []
    params = node.child_by_field_name("parameters")
    if params is None:
        return []
    out: Bindings = []
    for child in _named_children(params):
        if child.type == "parameter":
            out += _rust_pattern_bindings(child.child_by_field_name("pattern"), _child_text_by_field(child, "type", data), data)
        elif node.type == "closure_expression" and child.type not in ("mutable_specifier", "self_parameter", "closure_parameters"):
            out += _rust_pattern_bindings(child, "", data)
    return out

def declared_bindings(node: Node, data: bytes, lang: str) -> list[tuple[str, Binding]]:
    """Names a non-parameter node declares; bound after its own children."""
    if lang == "go":
        return _go_declared(node, data)
    if lang == "java":
        return _java_declared(node, data)
    if lang == "kotlin":
        return _kotlin_declared(node, data)
    if lang in _TS_JS_LANGS:
        return _ts_declared(node, data, lang)
    if lang in _C_CPP_LANGS:
        return _c_declared(node, data, lang)
    return _rust_declared(node, data) if lang == "rust" else []


def _go_literal_type(node: Node | None, data: bytes) -> str:
    """The written type of a Go `&` operand or composite literal, when it names one."""
    if (
        node is not None
        and node.type == "unary_expression"
        and _text(node.child_by_field_name("operator"), data) == "&"
    ):
        node = node.child_by_field_name("operand")
    typ = node.child_by_field_name("type") if node is not None and node.type == "composite_literal" else None
    return _text(typ, data) if typ is not None and typ.type in ("type_identifier", "qualified_type") else ""


def _go_declared(node: Node, data: bytes) -> Bindings:
    kind = node.type
    if kind == "short_var_declaration":
        names = _go_names(node.child_by_field_name("left"), data)
        right = node.child_by_field_name("right")
        values = _named_children(right) if right is not None else []
        if len(names) != len(values):
            return _many(names, Binding())
        return [(n, make_binding(_go_literal_type(v, data), "go")) for n, v in zip(names, values)
                if n and n != "_"]
    if kind in ("var_spec", "const_spec"):
        return _many((_text(c, data) for c in node.children if c.type == "identifier"), make_binding(_child_text_by_field(node, "type", data), "go"))
    if kind in ("var_declaration", "const_declaration"):
        return [e for child in _named_children(node) if child.type in ("var_spec", "const_spec") for e in _go_declared(child, data)]
    if kind in ("range_clause", "receive_statement"):
        return _many(_go_names(node.child_by_field_name("left"), data), Binding()) if ":=" in _text(node, data) else []
    if kind == "expression_list" and node.parent is not None and node.parent.type == "type_switch_statement" and _same_node(node.parent.child_by_field_name("alias"), node):
        return _many(_go_names(node, data), Binding())
    return []
def _java_catch_binding(node: Node, data: bytes) -> Bindings:
    name = _text(node.child_by_field_name("name"), data) or _text(_first_child_of_types(node, ("identifier",)), data)
    catch_type = _first_child_of_types(node, ("catch_type",))
    if catch_type is not None:
        raw = "" if "|" in _text(catch_type, data) else _text(catch_type, data)
    else:
        raw = _first_type(node, data, "type_identifier", "scoped_type_identifier", "generic_type")
    return _one(name, make_binding(raw, "java"))
def _java_declared(node: Node, data: bytes) -> Bindings:
    kind = node.type
    if kind == "local_variable_declaration":
        decls = _field_children(node, "declarator") or [c for c in _named_children(node) if c.type == "variable_declarator"]
        return [e for decl in decls for e in _one(_text(decl.child_by_field_name("name"), data), _java_typed(node, decl, data))]
    if kind == "variable_declarator" and node.parent is not None and node.parent.type in ("local_variable_declaration", "resource"):
        return _one(_text(node.child_by_field_name("name"), data), _java_typed(node.parent, node, data))
    if kind == "identifier" and node.parent is not None and node.parent.type == "enhanced_for_statement" and _same_node(node.parent.child_by_field_name("name"), node):
        return _one(_text(node, data), _java_typed(node.parent, node.parent, data))
    if kind == "resource":
        return _one(_text(node.child_by_field_name("name"), data), make_binding(_java_type_text(node, data), "java"))
    if kind == "catch_formal_parameter":
        return _java_catch_binding(node, data)
    if kind == "instanceof_expression":
        raw = _text(node.child_by_field_name("right"), data) or _first_type(node, data, "type_identifier", "scoped_type_identifier", "generic_type")
        return _one(_text(node.child_by_field_name("name"), data), make_binding(raw, "java"))
    return []
def _kotlin_catch_binding(node: Node, data: bytes) -> Bindings:
    variable = _first_child_of_types(node, ("variable_declaration",))
    if variable is not None:
        return _kotlin_variable_bindings(variable, data)
    return _one(_kotlin_ident(node, data), make_binding(_kotlin_type_text(node, data), "kotlin"))
def _kotlin_declared(node: Node, data: bytes) -> Bindings:
    kind = node.type
    if kind == "property_declaration":
        if node.parent is not None and node.parent.type == "class_body":
            return []
        variable = _first_child_of_types(node, ("variable_declaration", "multi_variable_declaration"))
        return _kotlin_variable_bindings(variable, data) if variable is not None else []
    if kind in ("variable_declaration", "multi_variable_declaration") and node.parent is not None:
        return _kotlin_variable_bindings(node, data) if node.parent.type in ("for_statement", "ERROR") else []
    if kind == "when_subject":
        variable = _first_child_of_types(node, ("variable_declaration", "multi_variable_declaration"))
        return _kotlin_variable_bindings(variable, data) if variable is not None else []
    if kind == "simple_identifier" and node.parent is not None and node.parent.type == "catch_block":
        named = _named_children(node.parent)
        return _kotlin_catch_binding(node.parent, data) if named and _same_node(named[0], node) else []
    if kind == "function_declaration" and node.parent is not None:
        return [] if node.parent.type in ("source_file", "class_body") else _one(_kotlin_ident(node, data), Binding(local_fn=True))
    return []
def _ts_for_keyword(node: Node, data: bytes) -> str:
    """The `var`/`let`/`const` keyword that opens a `for (...)` header."""
    left = node.child_by_field_name("left")
    if left is None:
        return ""
    text = data[node.start_byte : left.start_byte].decode("utf-8", errors="replace")
    match = re.search(r"\b(const|let|var)\b", text)
    return match.group(1) if match else ""
def _ts_for_declares(node: Node, data: bytes) -> bool:
    if node.child_by_field_name("left") is None:
        return False
    return _ts_for_keyword(node, data) in ("const", "let")
def _ts_for_left_bindings(left: Node | None, data: bytes) -> Bindings:
    if left is None:
        return []
    pattern = left.child_by_field_name("name") if left.type == "variable_declarator" else left
    return _many(_ts_pattern_names(pattern, data), Binding())
def _ts_declared(node: Node, data: bytes, lang: str) -> Bindings:
    if node.type not in _TS_DECLARED_TYPES:
        return []
    parent = node.parent
    if parent is None:
        return []
    if parent.type == "catch_clause" and _same_node(parent.child_by_field_name("parameter"), node):
        param = parent.child_by_field_name("parameter")
        return _many(_ts_pattern_names(param, data), _ts_pattern_binding(param, _ts_type_raw(parent, data), lang)) if param else []
    if parent.type == "for_in_statement" and _same_node(parent.child_by_field_name("left"), node) and _ts_for_declares(parent, data):
        return _ts_for_left_bindings(node, data)
    return []
def _c_is_function_decl(decl: Node | None) -> bool:
    cur = decl
    for _ in range(20):
        if cur is None:
            return False
        if cur.type in ("pointer_declarator", "reference_declarator", "array_declarator", "init_declarator", "parenthesized_declarator", "attributed_declarator"):
            cur = _c_child_decl(cur)
            continue
        if cur.type == "function_declarator":
            inner = cur.child_by_field_name("declarator")
            return inner is None or inner.type != "parenthesized_declarator"
        return False
    return False
def _c_declared(node: Node, data: bytes, lang: str) -> Bindings:
    kind = node.type
    if kind == "declaration":
        binding = make_binding(_child_text_by_field(node, "type", data), lang)
        return [e for decl in _c_declarators(node) for e in _many(_c_decl_names(decl, data), binding)]
    if kind == "parameter_list":
        return _c_param_list(node, data, lang) if node.parent is not None and node.parent.type == "catch_clause" else []
    if kind != "identifier" and not kind.endswith("declarator"):
        return []
    if node.parent is not None and node.parent.type == "for_range_loop":
        for decl in _c_declarators(node.parent):
            if _same_node(decl, node):
                return _many(_c_decl_names(node, data), make_binding(_child_text_by_field(node.parent, "type", data), lang))
    return []


def _rust_let_type(node: Node, data: bytes) -> str:
    """The type a Rust `let` writes, or the struct name of the value it binds."""
    written = _child_text_by_field(node, "type", data)
    if written:
        return written
    value = node.child_by_field_name("value")
    if value is not None and value.type == "struct_expression":
        return _child_text_by_field(value, "name", data)
    return ""


def _rust_declared(node: Node, data: bytes) -> Bindings:
    kind = node.type
    if kind == "let_declaration":
        return _rust_pattern_bindings(node.child_by_field_name("pattern"), _rust_let_type(node, data), data)
    if kind == "let_condition":
        return _rust_pattern_bindings(node.child_by_field_name("pattern"), "", data)
    if node.parent is not None:
        if node.parent.type == "match_arm" and _same_node(node.parent.child_by_field_name("pattern"), node):
            return _rust_pattern_bindings(node, "", data)
        if node.parent.type == "for_expression" and _same_node(node.parent.child_by_field_name("value"), node):
            return _rust_pattern_bindings(node.parent.child_by_field_name("pattern"), "", data)
    return []

def hoisted_bindings(node: Node, data: bytes, lang: str) -> list[tuple[Node, str, Binding]]:
    """JS/TS names that cover their whole block or function from its start."""
    if lang not in _TS_JS_LANGS:
        return []
    if node.type in _TS_FUNCTIONS:
        return _ts_function_hoisted(node, data, lang)
    return _ts_block_hoisted(node, data, lang) if node.type in _TS_HOIST_BLOCKS else []
def _ts_vd_hoisted(node: Node, data: bytes, lang: str) -> Hoisted:
    name_node = node.child_by_field_name("name")
    binding = ts_variable_binding(node, data, lang)
    if _ts_function_value(node):
        binding = replace(binding, local_fn=True)
    return [(node, name, binding) for name in _ts_pattern_names(name_node, data) if name and name != "_"]
def _ts_function_value(node: Node) -> bool:
    """Whether a declarator's value is a function written where it is declared."""
    value = node.child_by_field_name("value")
    return value is not None and value.type in _TS_FUNCTION_VALUES
def _ts_named_hoisted(node: Node, data: bytes, binding: Binding) -> Hoisted:
    """The one name a named declaration hoists, when it has a usable name."""
    name = _child_text_by_field(node, "name", data)
    return [(node, name, binding)] if name and name != "_" else []
def _ts_declarators_hoisted(node: Node, data: bytes, lang: str) -> Hoisted:
    """The bindings a declaration statement's direct declarators hoist."""
    return [
        e
        for vd in _named_children(node)
        if vd.type == "variable_declarator"
        for e in _ts_vd_hoisted(vd, data, lang)
    ]
def _ts_block_hoisted(node: Node, data: bytes, lang: str) -> Hoisted:
    """A block names its direct `const`/`let`/`function`/`class` declarations from its start.

    All cases of a `switch` share one block; a classic `for` names its header's declarations.
    """
    out: Hoisted = []
    for child in _named_children(node):
        if child.type in ("switch_case", "switch_default"):
            out += _ts_block_hoisted(child, data, lang)
        elif child.type in ("lexical_declaration", "variable_declaration"):
            out += _ts_declarators_hoisted(child, data, lang)
        elif child.type in ("function_declaration", "generator_function_declaration"):
            out += _ts_named_hoisted(child, data, Binding(local_fn=True))
        elif child.type == "class_declaration":
            out += _ts_named_hoisted(child, data, Binding())
    return out
def _ts_var_loop_hoisted(node: Node, data: bytes) -> Hoisted:
    """`for (var x of xs)`: a `var` loop variable covers its whole function."""
    left = node.child_by_field_name("left")
    if left is None:
        return []
    return [
        (left, name, Binding())
        for name in _ts_pattern_names(left, data)
        if name and name != "_"
    ]
def _ts_visit_var_hoist(node: Node, data: bytes, lang: str, out: Hoisted) -> None:
    """Collect the `var` and function declarations a function body hoists to its start."""
    kind = node.type
    if kind in ("function_declaration", "generator_function_declaration"):
        out += _ts_named_hoisted(node, data, Binding(local_fn=True))
        return
    if kind in _TS_FUNCTIONS or kind in (
        "class_declaration", "class", "class_static_block", "method_definition",
    ):
        return
    if kind == "variable_declaration":
        out += _ts_declarators_hoisted(node, data, lang)
        return
    if kind == "for_in_statement" and _ts_for_keyword(node, data) == "var":
        out += _ts_var_loop_hoisted(node, data)
    for child in _named_children(node):
        _ts_visit_var_hoist(child, data, lang, out)
def _ts_function_hoisted(node: Node, data: bytes, lang: str) -> Hoisted:
    body = node.child_by_field_name("body")
    if body is None or body.type != "statement_block":
        return []
    out: Hoisted = []
    _ts_visit_var_hoist(body, data, lang, out)
    return out
