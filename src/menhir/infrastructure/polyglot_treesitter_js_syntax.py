"""What a TypeScript or JavaScript file defines, read from its syntax tree.

Part of menhir.infrastructure.polyglot_treesitter. `js_definitions` finds the symbols and the code that belongs
to each. `read_facts` notes the types that are written down and the expressions that values come from, so that
`polyglot_treesitter_js_calls` can work out what a call leads to.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

if TYPE_CHECKING:
    from tree_sitter import Node

DECLARATIONS = ("lexical_declaration", "variable_declaration")
CLASSES = ("class_declaration", "abstract_class_declaration", "class")
FUNCTIONS = ("arrow_function", "function_expression", "generator_function", "function")
FUNCTION_DECLARATIONS = ("function_declaration", "generator_function_declaration")
FIELDS = ("public_field_definition", "field_definition")
#: Calls that give back their first argument with something around it, so the variable is that function.
_WRAPPERS = frozenset({
    "cache", "debounce", "forwardRef", "lazy", "memo", "memoize", "observer", "once", "throttle", "useCallback",
    "useEffectEvent",
})
#: Generic types that stand for the type inside them when one of its members is used.
_TRANSPARENT = frozenset({"NonNullable", "Partial", "Readonly", "Required"})
#: Types without a method of the project, so `A | string` still names `A`.
_VALUE_TYPES = frozenset("null undefined string number boolean bigint symbol void never".split())
NAMESPACES = ("internal_module", "module")
_TYPE_DECLARATIONS = (
    *CLASSES, *NAMESPACES, "interface_declaration", "type_alias_declaration", "enum_declaration",
)
#: What may replace a method of `module.exports = {...}`: a line that sets it, or one that sets any of them.
_EXPORT_SET = re.compile(rb"""\bexports\s*(?:\.\s*([\w$]+)|\[\s*["']([^"']+)["']\s*\])\s*(?:[-+*/%&|^?]{1,2})?=(?!=)""")
_EXPORTS_SET = re.compile(rb"\bmodule\.exports\s*=(?!=)")
_EXPORTS_MIXED = re.compile(
    rb"""\(\s*(?:module\.)?exports\s*,|=\s*module\.exports\b(?!\s*[=.\[(])|\bmodule\s*\["""
    rb"""|\bexports\s*\[(?!\s*["'])[^\]]*\]\s*=(?!=)"""
)
_EXPORTED_MEMBER = re.compile(r"(?:module\.)?exports\.([\w$]+)")
_MAX_NESTING = 8
_EXPORTS = ("exports.", "exports[", "module.exports")
_SETTING = ("assignment_expression", "augmented_assignment_expression", "for_in_statement")
_HOLDERS = ("export_statement", "expression_statement", "ambient_declaration")

#: An expression that a value can come from, as nested tuples: ("name", x), ("member", object, name),
#: ("call", function), ("new", class), ("await", e), ("type", name), ("module", specifier),
#: ("function", return type), ("object", members, spreads), ("shape", types of members) and ("super",).
#: None is anything else.
Expr = tuple[Any, ...]


class JsDefinition(NamedTuple):
    """A symbol, and the functions whose calls are its calls."""

    name: str
    kind: str  # class, function or method, as in SymbolEntry
    parent: str  # the class, or the object as in `api.cards`
    node: Node
    code: tuple[Node, ...] = ()
    wraps: Node | None = None  # `Card` of `const Row = memo(Card)`

    @property
    def path(self) -> str:
        return f"{self.parent}.{self.name}" if self.parent else self.name


class _Definitions(list[JsDefinition]):
    """*declared* is `_declared` of the file."""

    def __init__(self, declared: set[str] | None = None) -> None:
        super().__init__()
        self.declared = declared or set()


class JsValue(NamedTuple):
    """The written type of a variable or field ("" without one), and the expression it starts as."""

    type: str
    value: Expr | None = None


@dataclass
class JsType:
    """A class, an interface or a type alias. What a class itself holds is under `static x`."""

    concrete: bool = False  # a class, which `new` can make
    start: int = field(default=-1, metadata={"only_own_file": True})  # where that class is written
    bases: tuple[str, ...] = ()
    fields: dict[str, JsValue] = field(default_factory=dict)
    methods: dict[str, str] = field(default_factory=dict)  # name -> return type
    getters: dict[str, str] = field(default_factory=dict)  # name -> type of the value


@dataclass
class JsFacts:
    """What the top level of a file defines."""

    values: dict[str, JsValue] = field(default_factory=dict)
    types: dict[str, JsType] = field(default_factory=dict)
    #: What `Menu.Item = Item` and `Object.assign(Menu, { Item })` add to a name.
    added: dict[str, dict[str, Expr | None]] = field(default_factory=dict)
    #: Types declared below the top level. Such a name may mean another type there, so it is not followed.
    inner_types: frozenset[str] = frozenset()
    #: Names that an assignment sets somewhere in the file, so a `let` among them is not what it starts as.
    set_again: frozenset[str] = frozenset()
    #: What code in a function or a block sets on an object: `api.run = b` gives api -> run. `*` is any member.
    changed: dict[str, set[str]] = field(default_factory=dict)
    #: What `exports.x = ...` gives each name: a name of the file, or "" when that is unclear.
    exported: dict[str, str] = field(default_factory=dict)
    is_common_js: bool = False  # it sets `exports` somewhere
    declared: set[str] = field(default_factory=set)


# --- small readers --------------------------------------------------------------------------------


def text_of(node: Node | None, data: bytes) -> str:
    return data[node.start_byte:node.end_byte].decode("utf-8", errors="replace") if node is not None else ""


def string_of(node: Node | None, data: bytes) -> str:
    if node is None or node.type not in ("string", "template_string"):
        return ""
    return text_of(node, data).strip().strip("'\"`")


def field_text(node: Node, name: str, data: bytes) -> str:
    return text_of(node.child_by_field_name(name), data).strip()


def key_of(node: Node, data: bytes) -> str:
    """The name of a member in a class or an object, or "" for a computed one."""
    key = node.child_by_field_name("key") or node.child_by_field_name("name") or node.child_by_field_name("property")
    return "" if key is None or key.type == "computed_property_name" else text_of(key, data).strip("'\"")


def symbol_name(member: Node, data: bytes) -> str:
    """As `key_of`, and `[Symbol.iterator]` for a computed one."""
    return key_of(member, data) or field_text(member, "name", data)


def required(node: Node | None, data: bytes) -> str:
    """The specifier of a `require("x")` or `import("x")` call, awaited or not, or ""."""
    if node is not None and node.type == "await_expression":
        node = node.children[-1]
    if node is None or node.type != "call_expression":
        return ""
    function, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
    if function is None or arguments is None or text_of(function, data).strip() not in ("require", "import"):
        return ""
    return next((found for c in arguments.children if (found := string_of(c, data))), "")


def unwrap(node: Node | None) -> Node | None:
    """*node* without parentheses, `!`, `satisfies` and `as`."""
    while node is not None and node.type in (
        "parenthesized_expression", "non_null_expression", "satisfies_expression", "as_expression",
    ):
        node = next((c for c in node.children if c.is_named and c.type != "comment"), None)
    return node


def type_of(node: Node | None, data: bytes) -> str:
    """The one named type an annotation gives, or "". `Promise<X>` is `~X`, and `X | null` is `X`."""
    if node is None:
        return ""
    if node.type in ("type_annotation", "parenthesized_type", "readonly_type"):
        return type_of(next((c for c in node.children if c.is_named), None), data)
    if node.type in ("type_identifier", "nested_type_identifier", "identifier", "this_type"):
        return "" if _is_type_parameter(node, data) else text_of(node, data)
    if node.type == "union_type":
        found = {type_of(c, data) for c in _union(node) if c.type != "literal_type" and text_of(c, data) not in _VALUE_TYPES}
        return found.pop() if len(found) == 1 else ""
    if node.type == "intersection_type":
        parts = [type_of(c, data) or c.type == "object_type" for c in node.children if c.is_named]
        return next((p for p in parts if isinstance(p, str)), "") if all(parts) else ""
    if node.type == "generic_type":
        name = type_of(node.child_by_field_name("name"), data)
        arguments = node.child_by_field_name("type_arguments")
        if name not in _TRANSPARENT and name != "Promise":
            return name
        inner = type_of(next((c for c in arguments.children if c.is_named), None) if arguments else None, data)
        return f"~{inner}" if inner and name == "Promise" else inner
    return ""


def _is_type_parameter(node: Node, data: bytes) -> bool:
    """Whether *node* names the `T` of a `class Box<T>` or `function f<T>()` around it."""
    name = text_of(node, data)
    around = node.parent
    while around is not None:
        given = around.child_by_field_name("type_parameters")
        if given is not None and any(field_text(p, "name", data) == name for p in given.named_children):
            return True
        around = around.parent
    return False


def _union(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        part = stack.pop()
        if part.type == "union_type":
            stack.extend(part.children)
        elif part.is_named:
            yield part


def annotation(node: Node, data: bytes) -> str:
    return type_of(node.child_by_field_name("type"), data)


def typed_as(node: Node, data: bytes) -> Expr | None:
    """The written type of a variable or parameter, also when it is spelled out as `{ store: Store }`."""
    if name := annotation(node, data):
        return ("type", name)
    written = node.child_by_field_name("type")
    shape = next((c for c in written.children if c.type == "object_type"), None) if written is not None else None
    if shape is None:
        return None
    return ("shape", {key_of(m, data): annotation(m, data) for m in shape.children if m.type == "property_signature"})


def returned(function: Node, data: bytes) -> str:
    return type_of(function.child_by_field_name("return_type"), data)


# --- expressions ----------------------------------------------------------------------------------


def expression(node: Node | None, data: bytes, depth: int = 0) -> Expr | None:
    """*node* as an `Expr`, or None for an expression that is not followed."""
    if node is None or depth > _MAX_NESTING:
        return None
    kind = node.type
    if kind in ("identifier", "this", "shorthand_property_identifier"):
        return ("name", text_of(node, data))
    if kind == "super":
        return ("super",)
    if kind in ("parenthesized_expression", "non_null_expression", "satisfies_expression", "as_expression"):
        return _cast(node, data, depth)
    if kind == "member_expression":
        inner = expression(node.child_by_field_name("object"), data, depth + 1)
        return ("member", inner, field_text(node, "property", data)) if inner else None
    if kind == "await_expression":
        inner = expression(node.children[-1], data, depth + 1)
        return ("await", inner) if inner else None
    if kind == "new_expression":
        inner = expression(node.child_by_field_name("constructor"), data, depth + 1)
        return ("new", inner) if inner else None
    if kind == "call_expression":
        return _call(node, data, depth)
    if kind in FUNCTIONS:
        return ("function", returned(node, data))
    return None


def _cast(node: Node, data: bytes, depth: int) -> Expr | None:
    inner = [c for c in node.children if c.is_named and c.type != "comment"]
    if node.type == "as_expression" and len(inner) > 1 and (name := type_of(inner[1], data)):
        return ("type", name)
    return expression(inner[0], data, depth + 1) if inner else None


def _call(node: Node, data: bytes, depth: int) -> Expr | None:
    if specifier := required(node, data):
        return ("module", specifier)
    function = node.child_by_field_name("function")
    awaited = function is not None and function.type == "await_expression"  # `await load<T>()` is read this way
    inner = expression(function.children[-1] if awaited and function is not None else function, data, depth + 1)
    if inner is None:
        return None
    return ("await", ("call", inner)) if awaited else ("call", inner)


def value_expression(node: Node | None, data: bytes, depth: int = 0) -> Expr | None:
    """The expression a top-level variable starts as. Also reads object literals and wrapped functions."""
    node = unwrap(node) if node is not None and node.type != "as_expression" else node
    core = unwrap(node)
    if core is None or depth > _MAX_NESTING:
        return None
    if core.type == "object":
        return _object_expression(core, data, depth)
    if core.type == "call_expression":
        if (base := assigned_base(core, data)) is not None:
            return value_expression(base, data, depth + 1)
        if field_text(core, "function", data) in ("Object.freeze", "Object.seal"):
            return value_expression(next((a for a in _arguments(core) if a.is_named), None), data, depth + 1)
        if _wrapped(core, data) is not None:
            return ("function", "") if _wrapper(core, data) in _WRAPPERS else ("function", "", _call(core, data, depth))
    return expression(core if core.type in FUNCTIONS else node, data)


def is_accessor(method: Node) -> bool:
    return any(c.type in ("get", "set") for c in method.children)


def _object_expression(node: Node, data: bytes, depth: int) -> Expr:
    members: dict[str, Expr | None] = {}
    spreads = []
    for part in node.children:
        if part.type == "spread_element":
            spreads.append(expression(part.children[-1], data))
            members = dict.fromkeys(members)  # it may hold any of the names before it
        elif part.type == "shorthand_property_identifier":
            members[text_of(part, data)] = expression(part, data)
        elif part.type == "method_definition":
            members[key_of(part, data)] = None if is_accessor(part) else ("function", returned(part, data))
        elif part.type == "pair":
            members[key_of(part, data)] = value_expression(part.child_by_field_name("value"), data, depth + 1)
    return ("object", members, tuple(spreads))


def _arguments(call: Node) -> list[Node]:
    arguments = call.child_by_field_name("arguments")
    return [a for c in arguments.children if (a := unwrap(c)) is not None] if arguments is not None else []


def assigned_base(call: Node, data: bytes) -> Node | None:
    """`Menu` of `Object.assign(Menu, { Item })`."""
    function = call.child_by_field_name("function")
    if function is None or function.type != "member_expression" or text_of(function, data) != "Object.assign":
        return None
    return next((a for a in _arguments(call) if a.is_named), None)


def _wrapper(call: Node, data: bytes) -> str:
    function = call.child_by_field_name("function")
    if function is not None and function.type == "member_expression":
        return field_text(function, "property", data)
    return text_of(function, data)


def _wrapped(call: Node, data: bytes, top: bool = True) -> list[Node] | None:
    """The functions that *call* wraps, or None when its result is not taken to be a function.

    `memo(...)` and the like always give one. At the *top* of a file so does a plain call that is given a
    function to work with, such as `create((set) => ...)`. `items.map((i) => ...)` does not.
    """
    if (base := assigned_base(call, data)) is not None:
        return [base] if base.type in FUNCTIONS else None
    function = call.child_by_field_name("function")
    if function is None:
        return None
    given = [a for a in _arguments(call) if a.type in FUNCTIONS]
    if _wrapper(call, data) in _WRAPPERS:
        inner = [f for a in _arguments(call) if a.type == "call_expression" for f in _wrapped(a, data) or ()]
        return given or inner
    return given if given and top and function.type == "identifier" else None


# --- definitions ----------------------------------------------------------------------------------


def js_definitions(root: Node, data: bytes) -> list[JsDefinition]:
    """Every symbol of a file. What stands inside a function that is a symbol belongs to that one."""
    found = _Definitions(_declared(root, data))
    _define_children(root, data, found)
    return found


def _define(node: Node, data: bytes, found: _Definitions) -> bool:
    """Add what *node* defines. False when it defines nothing itself, so what stands in it may."""
    kind = node.type
    if kind in CLASSES:
        _define_class(node, field_text(node, "name", data), node, data, found)
    elif kind in ("interface_declaration", "type_alias_declaration", "enum_declaration"):
        _define_type(node, data, found)
    elif kind in NAMESPACES:
        _define_namespace(node, data, found)
    elif kind == "method_definition":  # in an object without a name, such as `app.use({ go() {...} })`
        found.append(JsDefinition(symbol_name(node, data), "method", "", node, (node,)))
    elif kind in FUNCTION_DECLARATIONS:
        found.append(JsDefinition(field_text(node, "name", data) or "default", "function", "", node, (node,)))
    elif kind == "variable_declarator":
        name = node.child_by_field_name("name")
        if name is not None and name.type == "identifier":
            _define_value(node.child_by_field_name("value"), text_of(name, data), "", node, data, found)
        else:
            _define_children(node, data, found)
    elif kind == "export_statement" and (value := default_export(node)) is not None:
        _define_value(value, "default", "", node, data, found)
    elif _is_whole_assignment(node) and (target := exported_target(node, data)):
        inner = _Definitions()
        _define_value(_assignment(node, data)[1], target, "", node, data, inner)
        found.extend(_inside("exports", inner) if target in found.declared else inner)
    else:
        return False
    return True


def _define_children(node: Node, data: bytes, found: _Definitions) -> None:
    stack = list(reversed(node.children))
    while stack:
        child = stack.pop()
        if not _define(child, data, found):
            stack.extend(reversed(child.children))


def _inside(space: str, inner: list[JsDefinition]) -> Iterator[JsDefinition]:
    """*inner* as members of *space*."""
    for one in inner:
        parent = f"{space}.{one.parent}" if one.parent else space
        yield one._replace(parent=parent, kind="class" if one.kind == "class" else "method")


def _declared(root: Node, data: bytes) -> set[str]:
    """The names that the file's own functions, classes and variables have at its top level."""
    names = set()
    for statement in root.children:
        node = statement.child_by_field_name("declaration") or statement
        if node.type in DECLARATIONS:
            names.update(field_text(c, "name", data) for c in node.children if c.type == "variable_declarator")
        elif node.type in (*FUNCTION_DECLARATIONS, *CLASSES):
            names.add(field_text(node, "name", data))
    return names


def _define_type(node: Node, data: bytes, found: _Definitions) -> None:
    name = field_text(node, "name", data)
    found.append(JsDefinition(name, "class", "", node))
    for body in _object_types(node):
        found.extend(
            JsDefinition(key_of(m, data), "method", name, m) for m in body.children if m.type == "method_signature"
        )


def _define_namespace(node: Node, data: bytes, found: _Definitions) -> None:
    """What `namespace N {...}` holds is stored under `N`. `declare module "x" {...}` adds no name."""
    name = node.child_by_field_name("name")
    inner = _Definitions()
    _define_children(node, data, inner)
    space = "" if name is None or name.type == "string" else text_of(name, data)
    found.extend(_inside(space, inner) if space else inner)


def default_export(node: Node) -> Node | None:
    """The value of `export default <value>`, unless it is a declaration with a name of its own."""
    declared = node.child_by_field_name("declaration")
    if declared is not None and any(c.type == "default" for c in node.children):
        return declared if declared.type in CLASSES and declared.child_by_field_name("name") is None else None
    return node.child_by_field_name("value")


def exported_target(node: Node, data: bytes) -> str:
    """`run` for `exports.run = ...`, and `exports` or the name written there for `module.exports = {...}`."""
    lefts, value = _assignment(node, data)
    if "module.exports" in lefts:
        right = unwrap(value)
        if right is None or right.type == "identifier":
            return ""
        return field_text(right, "name", data) or "exports" if right.type in (*FUNCTIONS, *CLASSES) else "exports"
    return next((match[1] for left in lefts if (match := _EXPORTED_MEMBER.fullmatch(left))), "")


def _is_whole_assignment(node: Node) -> bool:
    """Whether *node* is all of `a = b = value`, and not a later part of it."""
    if node.type != "assignment_expression":
        return False
    return node.parent is None or node.parent.type != "assignment_expression"


def _assignment(node: Node, data: bytes) -> tuple[list[str], Node | None]:
    """What `a = b = value` sets, and the value."""
    lefts: list[str] = []
    value: Node | None = node
    while value is not None and value.type == "assignment_expression":
        lefts.append(field_text(value, "left", data))
        value = value.child_by_field_name("right")
    return lefts, value


def names_set(node: Node, data: bytes) -> list[str]:
    """The names that an assignment, or a `for (x of xs)` without a declaration, gives another value."""
    if node.type not in _SETTING or node.child_by_field_name("kind") is not None:
        return []
    names, stack = [], [node.child_by_field_name("left")]
    while stack:
        part = stack.pop()
        if part is None or part.type in ("member_expression", "subscript_expression"):
            continue
        if part.type in ("identifier", "shorthand_property_identifier_pattern", "shorthand_property_identifier"):
            names.append(text_of(part, data))
        elif part.type in ("pair_pattern", "pair"):
            stack.append(part.child_by_field_name("value"))
        elif part.type in ("assignment_pattern", "object_assignment_pattern", "assignment_expression"):
            stack.append(part.child_by_field_name("left"))
        else:
            stack.extend(part.named_children)
    return names


def _define_value(
    value: Node | None, name: str, parent: str, node: Node, data: bytes, found: _Definitions
) -> None:
    core = unwrap(value)
    if core is None:
        return
    kind = "method" if parent else "function"
    if core.type in FUNCTIONS:
        found.append(JsDefinition(name, kind, parent, node, (core,)))
        _define_given_class(core, name, node, data, found)
    elif core.type in CLASSES:
        _define_class(core, name, node, data, found)
    elif core.type == "object":
        _define_members(core, f"{parent}.{name}" if parent else name, data, found)
    elif (made := made_in_place(core)) is not None:  # const api = new (class { get() {...} })()
        inner = _Definitions()
        _define_class(made, name, node, data, inner)
        found.extend(inner[1:])
    elif core.type == "call_expression":
        wrapped = _wrapped(core, data, node.type in FIELDS or _at_top(node))
        objects = [a for a in _arguments(core) if a.type == "object"]
        if wrapped is not None:
            named = None if wrapped else next((a for a in _arguments(core) if a.is_named), None)
            found.append(JsDefinition(name, kind, parent, node, tuple(wrapped), named))
        elif objects:  # const action = register({ perform() {...} })
            for given in objects:
                _define_members(given, f"{parent}.{name}" if parent else name, data, found)
        else:
            _define_children(core, data, found)
    else:
        _define_children(core, data, found)


def _define_given_class(function: Node, name: str, node: Node, data: bytes, found: _Definitions) -> None:
    """The class of `(Base) => class Tracker extends Base {...}`. One without a name goes by the function's."""
    body = function.child_by_field_name("body")
    if body is not None and body.type == "statement_block":
        last = next((c for c in reversed(body.named_children) if c.type == "return_statement"), None)
        body = next(iter(last.named_children), None) if last is not None else None
    body = unwrap(body)
    if body is None or body.type not in CLASSES:
        return
    own = field_text(body, "name", data)
    inner = _Definitions()
    _define_class(body, own or name, body if own else node, data, inner)
    found.extend(inner if own else inner[1:])


def made_in_place(node: Node) -> Node | None:
    """The class of `new (class { ... })()`."""
    made = unwrap(node.child_by_field_name("constructor")) if node.type == "new_expression" else None
    return made if made is not None and made.type in CLASSES else None


def _at_top(node: Node) -> bool:
    """Whether *node* is one of the file's own declarations, not one in a block or a callback."""
    parent = node.parent
    while parent is not None and parent.type in (*DECLARATIONS, "export_statement", "expression_statement"):
        parent = parent.parent
    return parent is None or parent.type == "program"


def _define_members(node: Node, parent: str, data: bytes, found: _Definitions) -> None:
    for part in node.children:
        name = symbol_name(part, data) if part.type in ("method_definition", "pair") else ""
        if not name or parent.count(".") > _MAX_NESTING:
            continue
        if part.type == "method_definition":
            found.append(JsDefinition(name, "method", parent, part, (part,)))
        else:
            _define_value(part.child_by_field_name("value"), name, parent, part, data, found)


def _define_class(node: Node, name: str, declaration: Node, data: bytes, found: _Definitions) -> None:
    if not name:
        return
    found.append(JsDefinition(name, "class", "", declaration))
    for member in _members(node):
        if member.type == "method_definition":
            found.append(JsDefinition(symbol_name(member, data), "method", name, member, (member,)))
        elif member.type == "abstract_method_signature":
            found.append(JsDefinition(key_of(member, data), "method", name, member))
        elif member.type in FIELDS:
            _define_value(member.child_by_field_name("value"), symbol_name(member, data), name, member, data, found)


def _members(node: Node) -> list[Node]:
    body = node.child_by_field_name("body")
    return body.children if body is not None else []


def _object_types(node: Node) -> list[Node]:
    """The `{ ... }` parts of an interface or a type alias."""
    if node.type == "interface_declaration":
        body = node.child_by_field_name("body")
        return [body] if body is not None else []
    value = node.child_by_field_name("value")
    parts = [] if value is None else value.children if value.type == "intersection_type" else [value]
    return [p for p in parts if p.type == "object_type"]


# --- facts ----------------------------------------------------------------------------------------


def read_facts(root: Node, data: bytes) -> JsFacts:
    facts = _read_blocks(root, data)
    facts.declared = _declared(root, data)
    _read_statements(facts, root, data)
    _forget_replaced(facts, data)
    for name in facts.changed.get("exports", set()) | facts.changed.get("module.exports", set()):
        facts.exported[name] = ""  # set in a function or an `if`
    return facts


def _read_statements(facts: JsFacts, body: Node, data: bytes) -> None:
    for statement in body.children:
        node = statement
        if node.type == "export_statement":
            if (value := default_export(node)) is not None:
                _note(facts, "default", value, data)
            node = node.child_by_field_name("declaration") or node
        if node.type == "ambient_declaration":
            node = next((c for c in node.children if c.is_named), node)
        if node.type == "expression_statement" and node.children[0].type in NAMESPACES:
            node = node.children[0]
        _note_statement(facts, node, data)


def _read_blocks(root: Node, data: bytes) -> JsFacts:
    """What needs a look at the whole file: types below the top level, and what is set there."""
    names: set[str] = set()
    set_again: set[str] = set()
    changed: dict[str, set[str]] = {}
    is_common_js = False
    top = [c for s in root.children for c in (s.children if s.type in _HOLDERS else (s,))]
    at_top = {node.id for node in top}
    stack = list(top)
    while stack:
        node = stack.pop()
        stack.extend(node.named_children)
        set_again.update(names_set(node, data))
        if node.type == "assignment_expression" and field_text(node, "left", data).startswith(_EXPORTS):
            is_common_js = True
        if node.id in at_top:
            continue
        if node.type in _TYPE_DECLARATIONS:
            names.update(field_text(node, "name", data).split("."))
        elif node.type == "import_alias":
            names.add(next((text_of(c, data) for c in node.children if c.type == "identifier"), ""))
        else:
            for owner, name in _members_set(node, data):
                changed.setdefault(owner, set()).add(name)
    for node in top:  # `namespace A.ns {}` declares `ns` inside `A`
        if node.type in NAMESPACES:
            names.update(field_text(node, "name", data).split(".")[1:])
    return JsFacts(inner_types=frozenset(names), set_again=frozenset(set_again), changed=changed, is_common_js=is_common_js)


def _members_set(node: Node, data: bytes) -> Iterator[tuple[str, str]]:
    """("api", "run") for `api.run = b`, and ("api", "*") for `api[x] = b` and `Object.assign(api, ...)`."""
    if node.type == "call_expression":
        if (base := assigned_base(node, data)) is not None and _is_statement(node):
            yield text_of(base, data), "*"
    elif node.type in _SETTING and (node.type != "assignment_expression" or _is_whole_assignment(node)):
        part: Node | None = node
        while part is not None and part.type in _SETTING:
            left = part.child_by_field_name("left")
            if left is not None and left.type in ("member_expression", "subscript_expression"):
                yield _set_on(left, data)
            part = part.child_by_field_name("right")


def _set_on(left: Node, data: bytes) -> tuple[str, str]:
    index = left.child_by_field_name("index")
    name = string_of(index, data) if index is not None else field_text(left, "property", data)
    return field_text(left, "object", data), name or "*"


def _is_statement(node: Node) -> bool:
    return node.parent is not None and node.parent.type == "expression_statement"


def _forget_replaced(facts: JsFacts, data: bytes) -> None:
    """Drop the methods of `module.exports = {...}` that another line of the file may replace."""
    value = facts.values.get("exports", JsValue("")).value
    if not value or value[0] != "object":
        return
    replaced = {(name or quoted).decode("utf-8", errors="replace") for name, quoted in _EXPORT_SET.findall(data)}
    every = len(_EXPORTS_SET.findall(data)) > 1 or _EXPORTS_MIXED.search(data) is not None
    for name, member in value[1].items():
        if member and member[0] == "function" and (every or name in replaced):
            value[1][name] = None


def _note_namespace(facts: JsFacts, node: Node, data: bytes) -> None:
    """`namespace N {...}` is an object that holds its functions, and its types are `N.X`."""
    space, body = field_text(node, "name", data), node.child_by_field_name("body")
    if body is None or space[:1] in "'\"":
        return
    inner = JsFacts(set_again=facts.set_again)
    _read_statements(inner, body, data)
    facts.types.update({f"{space}.{name}": found for name, found in inner.types.items()})
    members = {n: v.value for n, v in inner.values.items() if v.value and v.value[0] == "function"}
    if members and space not in facts.values and space not in facts.types:
        facts.values[space] = JsValue("", ("object", members, ()))


def _note_statement(facts: JsFacts, node: Node, data: bytes) -> None:
    if node.type == "expression_statement":
        _note_expression(facts, node.children[0], data)
    elif node.type in DECLARATIONS:
        _note_variables(facts, node, data)
    elif node.type in FUNCTION_DECLARATIONS or node.type == "function_signature":
        name = field_text(node, "name", data) or "default"
        before = facts.values.get(name, JsValue("")).value
        overload = before[1] if before and before[0] == "function" else None
        facts.values[name] = JsValue("", ("function", _overloaded(overload, node, data)))
    elif node.type in CLASSES:
        facts.types[field_text(node, "name", data) or "default"] = _class_facts(node, data)
    elif node.type in ("interface_declaration", "type_alias_declaration"):
        _note_type(facts, node, data)
    elif node.type in NAMESPACES:
        _note_namespace(facts, node, data)


def _note_expression(facts: JsFacts, node: Node, data: bytes) -> None:
    if node.type == "assignment_expression":
        _note_assignment(facts, node, data)
    elif node.type == "call_expression" and (base := assigned_base(node, data)) is not None:
        if base.type == "identifier":
            _note_added(facts, text_of(base, data), node, data)


def _note_variables(facts: JsFacts, node: Node, data: bytes) -> None:
    for declarator in (c for c in node.children if c.type == "variable_declarator"):
        name = declarator.child_by_field_name("name")
        if name is not None and name.type == "identifier":
            value = declarator.child_by_field_name("value")
            if node.children[0].type != "const" and text_of(name, data) in facts.set_again:
                value = None
            _note(facts, text_of(name, data), value, data, annotation(declarator, data))


def _overloaded(before: str | None, function: Node, data: bytes) -> str:
    """The return type of a function whose earlier overloads return *before*, "" when they differ."""
    given = returned(function, data)
    if before is None or before == given:
        return given
    return "" if function.child_by_field_name("return_type") is not None else before


def _note_assignment(facts: JsFacts, node: Node, data: bytes) -> None:
    value = _assignment(node, data)[1]
    name = exported_target(node, data)
    if not name:
        owner, _, member = field_text(node, "left", data).partition(".")
        if owner.isidentifier() and member.isidentifier():
            facts.added.setdefault(owner, {})[member] = value_expression(value, data)
        return
    exported = [m[1] for left in _assignment(node, data)[0] if (m := _EXPORTED_MEMBER.fullmatch(left))]
    if value is not None and value.type == "identifier":
        facts.exported.update(dict.fromkeys(exported, text_of(value, data)))
        return
    # A name of the file's own stays what it is there: `const api = a(); exports.api = b();`
    key = f"exports.{name}" if name in facts.declared else name
    _note(facts, key, value, data)
    facts.exported.update(dict.fromkeys(exported, key))


def _note(facts: JsFacts, name: str, value: Node | None, data: bytes, annotated: str = "") -> None:
    core = unwrap(value)
    made = made_in_place(core) if core is not None else None
    if core is not None and core.type in CLASSES:
        facts.types[name] = _class_facts(core, data)
    elif made is not None:
        facts.types[name], facts.values[name] = _class_facts(made, data), JsValue(name)
    else:
        facts.values[name] = JsValue(annotated, value_expression(value, data))
        if core is not None and core.type == "call_expression" and assigned_base(core, data) is not None:
            _note_added(facts, name, core, data)
            if (base := assigned_base(core, data)) is not None and base.type == "identifier":
                _note_added(facts, text_of(base, data), core, data)


def _note_added(facts: JsFacts, name: str, call: Node, data: bytes) -> None:
    """`Object.assign(name, { Item })`. An argument that is not read may replace any member."""
    for given in [a for a in _arguments(call) if a.is_named][1:]:
        members = value_expression(given, data)
        if members and members[0] == "object" and not members[2]:
            facts.added.setdefault(name, {}).update(members[1])
        else:
            facts.changed.setdefault(name, set()).add("*")


def _note_type(facts: JsFacts, node: Node, data: bytes) -> None:
    """An interface or alias. Interfaces of one name add up, also to a class of that name."""
    found = facts.types.setdefault(field_text(node, "name", data), JsType())
    bases = [type_of(c, data) for clause in node.children if clause.type == "extends_type_clause"
             for c in clause.children if c.is_named]
    if node.type == "type_alias_declaration" and (value := node.child_by_field_name("value")) is not None:
        parts = value.children if value.type == "intersection_type" else [value]
        bases = [type_of(p, data) for p in parts if p.is_named]
    found.bases += tuple(b for b in bases if b)
    for body in _object_types(node):
        for member in body.children:
            if member.type == "method_signature":
                name = key_of(member, data)
                found.methods[name] = _overloaded(found.methods.get(name), member, data)
            elif member.type == "property_signature":
                found.fields.setdefault(key_of(member, data), JsValue(annotation(member, data)))


def _class_facts(node: Node, data: bytes) -> JsType:
    found = JsType(True, node.start_byte, tuple(_extended(node, data)))
    started: set[str] = set()  # fields with a value where they are declared
    for member in _members(node):
        name = key_of(member, data)
        if any(c.type == "static" for c in member.children):
            name = f"static {name}"
        if member.type in FIELDS:
            found.fields[name] = JsValue(annotation(member, data), value_expression(member.child_by_field_name("value"), data))
            started.update({name} if found.fields[name].value else ())
        elif member.type in ("method_definition", "abstract_method_signature"):
            if any(c.type == "get" for c in member.children):
                found.getters[name] = returned(member, data)
            elif not any(c.type == "set" for c in member.children):
                found.methods[name] = returned(member, data)
            if name == "constructor":
                _constructor_fields(member, data, found)
    for name, times in _fields_set(node, data).items():
        value = found.fields.get(name)
        if value is not None and not value.type and times > (0 if name in started else 1):
            found.fields[name] = JsValue("")
    return found


def _fields_set(node: Node, data: bytes) -> dict[str, int]:
    """How often `this.x = ...` stands in a class, by name."""
    times: dict[str, int] = {}
    stack = list(_members(node))
    while stack:
        part = stack.pop()
        stack.extend(part.named_children)
        if part.type in _SETTING and (left := part.child_by_field_name("left")) is not None:
            owner, name = _set_on(left, data) if left.type == "member_expression" else ("", "")
            if owner == "this":
                times[name] = times.get(name, 0) + 1
    return times


def _extended(node: Node, data: bytes) -> Iterator[str]:
    for heritage in (c for c in node.children if c.type == "class_heritage"):
        for clause in heritage.children:
            value = clause.child_by_field_name("value") if clause.type == "extends_clause" else clause
            if value is not None and value.type in ("identifier", "member_expression"):
                yield text_of(value, data)


def _constructor_fields(node: Node, data: bytes, found: JsType) -> None:
    """Fields a constructor declares as parameters, or sets from one or from `new X()`."""
    types: dict[str, str] = {}
    parameters = node.child_by_field_name("parameters")
    for parameter in parameters.children if parameters is not None else ():
        name = field_text(parameter, "pattern", data)
        types[name] = annotation(parameter, data) if name else ""
        if any(c.type in ("accessibility_modifier", "override_modifier", "readonly") for c in parameter.children):
            found.fields[name] = JsValue(types[name])
    body = node.child_by_field_name("body")
    own = _names_declared(parameters, data) | _names_declared(body, data)
    for statement in body.children if body is not None else ():
        assigned = statement.children[0] if statement.type == "expression_statement" else None
        if assigned is None or assigned.type != "assignment_expression":
            continue
        left, value = field_text(assigned, "left", data), expression(assigned.child_by_field_name("right"), data)
        name = left.removeprefix("this.")
        if name == left or "." in name or (name in found.fields and found.fields[name] != JsValue("")):
            continue
        if value and value[0] == "name":
            found.fields[name] = JsValue(types.get(value[1], ""))
        elif value and value[0] == "new":
            made = field_text(assigned.child_by_field_name("right"), "constructor", data).partition(".")[0]
            found.fields[name] = JsValue("", None if made in own else value)


def _names_declared(node: Node | None, data: bytes) -> set[str]:
    """The parameters and variables written in *node*."""
    names: set[str] = set()
    stack = [node] if node is not None else []
    while stack:
        part = stack.pop()
        if part.type in ("required_parameter", "optional_parameter", "variable_declarator"):
            pattern = part.child_by_field_name("pattern") or part.child_by_field_name("name")
            names.update(re.findall(r"[\w$]+", text_of(pattern, data)))
        elif part.type == "identifier" and part.parent is not None and part.parent.type == "formal_parameters":
            names.add(text_of(part, data))
        stack.extend(part.named_children)
    return names

