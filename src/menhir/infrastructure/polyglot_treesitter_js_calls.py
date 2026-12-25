"""Which function, method or class each call in a TypeScript or JavaScript file leads to.

Part of menhir.infrastructure.polyglot_treesitter.

A call gets a link only when names, written types and `new` say what it calls. A name is looked up the way the
language does it: the innermost block that declares it, then the file, then what the file imports. So a local
value hides a function of the same name, and a value of unknown type links to nothing.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING, NamedTuple

from menhir.infrastructure.polyglot_treesitter_core import _parse_tree
from menhir.infrastructure.polyglot_treesitter_js import JsModules, JsRef
from menhir.infrastructure.polyglot_treesitter_js_syntax import (
    CLASSES,
    FIELDS,
    FUNCTION_DECLARATIONS,
    FUNCTIONS,
    NAMESPACES,
    Expr,
    JsDefinition,
    JsType,
    JsValue,
    expression,
    js_definitions,
    key_of,
    names_set,
    returned,
    text_of,
    typed_as,
)

from menhir.infrastructure.project_scanner_core import CallEdge

if TYPE_CHECKING:
    from tree_sitter import Node

    from menhir.infrastructure.polyglot_treesitter_resolve import PolyglotSymbolIndex

_CALLS = ("call_expression", "new_expression", "jsx_opening_element", "jsx_self_closing_element")
_BLOCKS = ("statement_block", "for_statement", "for_in_statement", "switch_body", "catch_clause", "class_static_block")
#: Longest chain of names, types and base classes followed for one call.
_MAX_STEPS = 24


class _Found(NamedTuple):
    """What an expression stands for. *kind* is function, class, instance, object, module or promise.

    A literal is the object that a method stands in, whatever is done with that object.

    *owner* is the class or object that a method belongs to, and *returns* the type a function gives back.
    """

    kind: str
    path: str
    name: str = ""
    owner: str = ""
    returns: str = ""
    inner: _Found | None = None  # what a promise gives


class _Binding(NamedTuple):
    """A name that a block or a function declares, and the bytes in which it holds."""

    start: int
    end: int
    at: int
    value: Expr | None
    known: _Found | None = None


class _Scope(NamedTuple):
    """Where the walk stands: the symbol that calls count for, and the innermost block."""

    caller: str
    start: int = -1  # -1 at the top level of the file
    end: int = -1
    function: tuple[int, int] = (-1, -1)  # where a `var` holds


class JsCalls:
    """The calls of one file."""

    def __init__(self, path: str, root: Node, data: bytes, modules: JsModules, index: PolyglotSymbolIndex) -> None:
        self._path = path
        self._data = data
        self._modules = modules
        self._index = index
        self._bindings: dict[str, list[_Binding]] = {}
        self._sites: list[tuple[str, Node]] = []
        self._set: dict[str, list[int]] = {}  # name -> where it is given another value
        self._definitions = {d.node.id: d for d in js_definitions(root, data)}
        self._code = {c.id: d for d in self._definitions.values() for c in d.code}
        self._walk(root)

    def edges(self) -> Iterator[tuple[str, str]]:
        """(caller, called symbol) of every call that is followed."""
        for caller, node in self._sites:
            if (found := self._called(node)) and (symbol := self._symbol(found)):
                yield caller, symbol
        for definition in self._definitions.values():
            if definition.wraps is not None:
                found = self._value(expression(definition.wraps, self._data), self._path, definition.wraps.start_byte)
                if found and (symbol := self._symbol(found)):
                    yield self._symbol_of(definition), symbol

    # --- the walk ---------------------------------------------------------------------------------

    def _walk(self, root: Node) -> None:
        stack = [(root, _Scope(""))]
        while stack:
            node, scope = stack.pop()
            if node.type in _CALLS and scope.caller:
                self._sites.append((scope.caller, node))
            for name in names_set(node, self._data):
                self._set.setdefault(name, []).append(node.start_byte)
            if (definition := self._code.get(node.id)) is not None:
                scope = scope._replace(caller=self._symbol_of(definition))
            scope = self._enter(node, scope)
            stack.extend((child, scope) for child in reversed(node.children))

    def _enter(self, node: Node, scope: _Scope) -> _Scope:
        """Bind what *node* declares. Gives the scope of what stands in it."""
        kind = node.type
        if kind in FUNCTIONS or kind in FUNCTION_DECLARATIONS or kind == "method_definition":
            scope = self._enter_function(node, scope)
        elif kind in CLASSES:
            self._enter_class(node, scope)
        elif kind in FIELDS and any(c.type == "static" for c in node.children):
            self._enter_static_field(node, scope)
        elif kind in _BLOCKS:
            scope = self._enter_block(node, scope)
        elif kind == "variable_declarator":
            self._declare_variable(node, scope)
        elif kind in NAMESPACES and scope.start >= 0:
            self._bind(text_of(node.child_by_field_name("name"), self._data), scope, node, None)
        return scope

    def _symbol_of(self, definition: JsDefinition) -> str:
        if definition.kind == "method":
            return self._index.methods.get(self._path, {}).get((definition.parent, definition.name), "")
        return self._index.functions.get(self._path, {}).get(definition.name, "")

    def _bind(self, name: str, scope: _Scope, at: Node, value: Expr | None, known: _Found | None = None) -> None:
        if name:
            self._bindings.setdefault(name, []).append(_Binding(scope.start, scope.end, at.start_byte, value, known))

    def _enter_function(self, node: Node, scope: _Scope) -> _Scope:
        name = text_of(node.child_by_field_name("name"), self._data)
        definition = self._definitions.get(node.id)
        if node.type in FUNCTION_DECLARATIONS and scope.start >= 0:
            self._bind(name, scope, node, ("function", returned(node, self._data)), self._as_function(definition, node))
        inner = _Scope(scope.caller, node.start_byte, node.end_byte, (node.start_byte, node.end_byte))
        if node.type in FUNCTIONS and name:
            self._bind(name, inner, node, None)
        if node.type != "arrow_function":
            self._bind("this", inner, node, None, self._this(self._code.get(node.id), node))
        parameters = node.child_by_field_name("parameters")
        for parameter in parameters.children if parameters is not None else [node.child_by_field_name("parameter")]:
            if parameter is None or not parameter.is_named:
                continue
            pattern = parameter.child_by_field_name("pattern") or parameter
            given = typed_as(parameter, self._data) or expression(parameter.child_by_field_name("value"), self._data)
            self._declare(pattern, inner, parameter, given)
        return inner

    def _as_function(self, definition: JsDefinition | None, node: Node) -> _Found | None:
        """A function that has a symbol, although it stands in a block, such as a helper in `describe(...)`."""
        if definition is None or definition.kind == "class":
            return None
        function = definition.code[0] if definition.code else node
        return _Found("function", self._path, definition.name, definition.parent, returned(function, self._data))

    def _this(self, definition: JsDefinition | None, node: Node) -> _Found | None:
        if definition is None or not definition.parent:
            return None
        made = self._modules.facts(self._path).types.get(definition.parent)
        if made is None:
            return _Found("literal", self._path, definition.parent)
        if node.type == "method_definition" and node.parent is not None and node.parent.parent is not None:
            if node.parent.type == "class_body" and node.parent.parent.start_byte != made.start:
                return None  # a class in a block, with the name of one at the top
        static = any(c.type == "static" for c in node.children)
        return _Found("class" if static else "instance", self._path, definition.parent)

    def _enter_static_field(self, node: Node, scope: _Scope) -> None:
        """In `static load = () => this.x()`, `this` is the class."""
        this = self._local("this", node.start_byte, _MAX_STEPS)
        inner = scope._replace(start=node.start_byte, end=node.end_byte)
        self._bind("this", inner, node, None, this._replace(kind="class") if this else None)

    def _enter_class(self, node: Node, scope: _Scope) -> None:
        definition = self._definitions.get(node.id) or self._definitions.get(node.parent.id if node.parent else -1)
        name = text_of(node.child_by_field_name("name"), self._data)
        full = definition.path if definition is not None else name
        inner = _Scope("", node.start_byte, node.end_byte)
        top = self._modules.facts(self._path).types.get(full)
        is_top = top is not None and top.start == node.start_byte
        self._bind("this", inner, node, None, _Found("instance", self._path, full) if is_top else None)
        if scope.start >= 0:  # not the class of that name at the top of the file, if there is one
            is_known = definition is not None and (is_top or top is None)
            self._bind(name, scope, node, None, _Found("class", self._path, full) if is_known else None)

    def _enter_block(self, node: Node, scope: _Scope) -> _Scope:
        inner = scope._replace(start=node.start_byte, end=node.end_byte)
        if node.type == "for_in_statement" and (left := node.child_by_field_name("left")) is not None:
            kind = node.child_by_field_name("kind")
            hoisted = kind is not None and kind.type == "var"
            self._declare(left, self._whole_function(scope) if hoisted else inner, left, None)
        elif node.type == "catch_clause" and (caught := node.child_by_field_name("parameter")) is not None:
            self._declare(caught, inner, caught, None)
        return inner

    def _whole_function(self, scope: _Scope) -> _Scope:
        start, end = scope.function
        return scope._replace(start=start, end=end) if start >= 0 else scope._replace(start=0, end=len(self._data))

    def _declare_variable(self, node: Node, scope: _Scope) -> None:
        pattern = node.child_by_field_name("name")
        if pattern is None or (scope.start < 0 and pattern.type == "identifier"):
            return  # the file's own names are in its facts
        if scope.start < 0 or (node.parent is not None and node.parent.type == "variable_declaration"):
            scope = self._whole_function(scope)
        value = typed_as(node, self._data) or expression(node.child_by_field_name("value"), self._data)
        self._declare(pattern, scope, node, value, self._as_function(self._definitions.get(node.id), node))

    def _declare(
        self, pattern: Node, scope: _Scope, at: Node, value: Expr | None, known: _Found | None = None
    ) -> None:
        """Bind the names in *pattern*, each to the part of *value* it takes."""
        kind = pattern.type
        if kind in ("identifier", "this", "shorthand_property_identifier_pattern"):
            name = text_of(pattern, self._data)
            taken = ("member", value, name) if value and kind.startswith("shorthand") else value
            self._bind(name, scope, at, taken, known)
        elif kind == "pair_pattern":
            inner = pattern.child_by_field_name("value")
            if inner is not None:
                key = key_of(pattern, self._data)
                self._declare(inner, scope, at, ("member", value, key) if value and key else None)
        elif kind in ("assignment_pattern", "object_assignment_pattern"):
            left = pattern.child_by_field_name("left")
            if left is not None:
                self._declare(left, scope, at, value)
        else:
            for child in pattern.children:
                if child.is_named and child.type not in ("type_annotation", "decorator"):
                    self._declare(child, scope, at, value if kind == "object_pattern" else None)

    # --- what a call leads to ---------------------------------------------------------------------

    def _called(self, node: Node) -> _Found | None:
        """The function or class that a call, `new` or JSX element runs."""
        at = node.start_byte
        if node.type == "new_expression":
            return self._value(expression(node.child_by_field_name("constructor"), self._data), self._path, at)
        if node.type != "call_expression":
            name = node.child_by_field_name("name")
            if name is None or (name.type == "identifier" and text_of(name, self._data)[:1].islower()):
                return None
            return self._value(expression(name, self._data), self._path, at)
        called = expression(node, self._data)
        if called and called[0] == "await":
            called = called[1]
        if not called or called[0] != "call":
            return None
        if called[1] == ("super",):
            this = self._local("this", at, _MAX_STEPS)
            return next(self._bases(this), None) if this else None
        function = called[1]
        if function[0] == "member":
            found = self._taken(function[1], function[2], self._path, at, _MAX_STEPS, run=True)
        else:
            found = self._value(function, self._path, at)
        return found if found and found.kind == "function" else None

    def _symbol(self, found: _Found) -> str | None:
        if found.kind == "class":
            return self._index.classes.get(found.path, {}).get(found.name)
        if found.kind != "function":
            return None
        if found.owner:
            return self._index.methods.get(found.path, {}).get((found.owner, found.name))
        return self._index.functions.get(found.path, {}).get(found.name)

    def _value(self, expr: Expr | None, path: str, at: int, steps: int = _MAX_STEPS) -> _Found | None:
        """What *expr* stands for at byte *at* of this file, or at the top level of another file (*at* is -1)."""
        if expr is None or steps <= 0:
            return None
        kind, rest = expr[0], expr[1:]
        if kind == "name":
            return self._name(rest[0], path, at, steps - 1)
        if kind == "member":
            return self._taken(rest[0], rest[1], path, at, steps - 1)
        if kind == "type":
            return self._typed(rest[0], path, steps - 1)
        if kind == "module":
            target = self._modules.module(path, rest[0])
            return self._thing(target, steps - 1) if target else None
        inner = self._value(rest[0], path, at, steps - 1) if kind in ("new", "call", "await") else None
        if inner is None:
            return None
        if kind == "new":
            return _Found("instance", inner.path, inner.name) if inner.kind == "class" else None
        if kind == "call":
            return self._returned(inner, steps - 1) if inner.kind == "function" else None
        return inner.inner if inner.kind == "promise" else inner

    def _taken(self, owner: Expr, name: str, path: str, at: int, steps: int, run: bool = False) -> _Found | None:
        """What `owner.name` stands for, or what calling it runs."""
        if owner[0] == "shape":
            return self._typed(owner[1].get(name, ""), path, steps)
        if owner[0] == "super":
            this = self._local("this", at, steps)
            bases = self._bases(this) if this else ()
            above = (self._member(b._replace(kind=this.kind), name, steps, run) for b in bases) if this else ()
            return next((m for m in above if m), None)
        found = self._value(owner, path, at, steps)
        return self._member(found, name, steps, run) if found else None

    def _local(self, name: str, at: int, steps: int) -> _Found | None:
        """What the innermost block around *at* that declares *name* says it is."""
        inner = [b for b in self._bindings.get(name, ()) if b.start <= at < b.end]
        if not inner:
            return None
        found = max(inner, key=lambda b: (b.start, b.at <= at, b.at))
        typed = found.value is not None and found.value[0] in ("type", "shape")
        if not typed and any(found.start <= s < found.end for s in self._set.get(name, ())):
            return None
        if found.known:
            return found.known
        # A declaration that uses its own name means the one outside: `const store = store.of(x)`.
        outside = found.start - 1 if found.value and _uses(found.value, name) else found.at
        return self._value(found.value, self._path, outside, steps)

    def _name(self, name: str, path: str, at: int, steps: int) -> _Found | None:
        if at >= 0 and any(b.start <= at < b.end for b in self._bindings.get(name, ())):
            return self._local(name, at, steps)
        ref = self._modules.named(path, name)
        return self._thing(ref, steps) if ref else None

    def _thing(self, ref: JsRef, steps: int) -> _Found | None:
        """What a top-level name of a file is."""
        if ref.name == "*":
            return _Found("module", ref.path)
        facts = self._modules.facts(ref.path)
        first, _, rest = ref.name.partition(".")
        if rest and ref.name not in facts.types and ref.name not in facts.values:  # of what `module.exports` is
            owner = self._thing(JsRef(ref.path, first), steps - 1)
            return self._member(owner, rest, steps) if owner else None
        value = facts.values.get(ref.name)
        if value is None:
            made = facts.types.get(ref.name)
            return _Found("class", ref.path, ref.name) if made and made.concrete else None
        kind = value.value[0] if value.value else ""
        if value.value and len(value.value) > 2 and kind == "function":  # `const db: Client = make(() => ...)`
            made = self._typed(value.type, ref.path, steps) or self._value(value.value[2], ref.path, -1, steps - 1)
            if made is not None and not self._is_callable(made):
                return made
        if kind == "function" and value.value:
            if rest:  # `exports.run = function () {...}` beside a `run` of the file's own
                return _Found("function", ref.path, rest, first, value.value[1])
            return _Found("function", ref.path, ref.name, returns=value.value[1])
        if kind == "object":
            return _Found("object", ref.path, ref.name)
        return self._typed(value.type, ref.path, steps) if value.type else self._value(value.value, ref.path, -1, steps)

    def _is_callable(self, found: _Found) -> bool:
        """Whether *found* is of a type with no member of its own, as `interface Handler { (c: Context): void }`."""
        made = self._modules.facts(found.path).types.get(found.name) if found.kind == "instance" else None
        return made is not None and not (made.concrete or made.bases or made.fields or made.methods or made.getters)

    def _typed(self, written: str, path: str, steps: int) -> _Found | None:
        """A value of a written type, if the project defines that type."""
        if not written or steps <= 0:
            return None
        if written.startswith("~"):
            return _Found("promise", path, inner=self._typed(written[1:], path, steps))
        ref = self._modules.type_named(path, written)
        if ref is None or ref.name not in self._modules.facts(ref.path).types:
            return None
        return _Found("instance", ref.path, ref.name)

    def _returned(self, function: _Found, steps: int) -> _Found | None:
        if function.returns == "this":
            return function.inner
        return self._typed(function.returns, function.path, steps)

    def _member(self, owner: _Found, name: str, steps: int, run: bool = False) -> _Found | None:
        """*name* of *owner*. A getter is the value it gives, or the getter itself when that value is *run*."""
        if steps <= 0 or name == "constructor":
            return None
        if owner.kind == "module":
            ref = self._modules.exported(owner.path, name)
            return self._thing(ref, steps - 1) if ref else None
        if owner.kind == "literal" and (owner.name, name) in self._index.methods.get(owner.path, {}):
            return _Found("function", owner.path, name, owner.name)
        facts = self._modules.facts(owner.path)
        if owner.kind != "instance" and not owner.owner and facts.changed.get(owner.name, set()) & {name, "*"}:
            return None
        added = facts.added.get(owner.name, {}) if not owner.owner else {}
        if name in added and owner.kind != "instance":
            return self._value(added[name], owner.path, -1, steps - 1)
        if owner.kind in ("object", "literal"):
            return self._object_member(owner, name, steps)
        found = self._class_member(owner, name, steps, run) if owner.kind in ("instance", "class") else None
        if found is None and owner.kind in ("function", "class") and not owner.owner:
            ref = self._modules.beside_whole(owner.path, owner.name, name)
            return self._thing(ref, steps - 1) if ref else None
        return found

    def _class_member(self, owner: _Found, name: str, steps: int, run: bool) -> _Found | None:
        key = f"static {name}" if owner.kind == "class" else name
        for path, class_name, facts in self._lineage(owner.path, owner.name, steps):
            if key in facts.methods:
                return _Found("function", path, name, class_name, facts.methods[key], owner)
            if key in facts.getters:
                getter = _Found("function", path, name, class_name)
                return getter if run else self._typed(facts.getters[key], path, steps - 1)
            if key in facts.fields:
                return self._field(facts.fields[key], path, class_name, name, steps)
        return None

    def _field(self, value: JsValue, path: str, class_name: str, name: str, steps: int) -> _Found | None:
        if value.value and value.value[0] == "function":
            return _Found("function", path, name, class_name, value.value[1])
        if value.type:
            return self._typed(value.type, path, steps - 1)
        return self._value(value.value, path, -1, steps - 1)

    def _object_member(self, owner: _Found, name: str, steps: int) -> _Found | None:
        values = self._modules.facts(owner.path).values
        first, *nested = (owner.name,) if owner.name in values else owner.name.split(".")
        value = values.get(first)
        if value is None:
            return None
        if value.type and not nested:  # `const api: Api = {...}`: the type is what its users see
            typed = self._typed(value.type, owner.path, steps - 1)
            if typed and (found := self._member(typed, name, steps - 1)):
                return found
        literal = value.value
        for part in nested:
            literal = literal[1].get(part) if literal and literal[0] == "object" else None
        if not literal or literal[0] != "object":
            return None
        member = literal[1].get(name)
        if member is None:
            return self._spread_member(literal[2], owner.path, name, steps - 1) if name not in literal[1] else None
        if member[0] == "function":
            return _Found("function", owner.path, name, owner.name, member[1], owner)
        if member[0] == "object":
            return _Found("object", owner.path, f"{owner.name}.{name}")
        return self._value(member, owner.path, -1, steps - 1)

    def _spread_member(self, spreads: tuple[Expr | None, ...], path: str, name: str, steps: int) -> _Found | None:
        """*name* of `{ ...a, ...b }`: the last one that has it. One that is not known may have it."""
        for spread in reversed(spreads):
            found = self._value(spread, path, -1, steps)
            if found is None:
                return None
            member = self._member(found, name, steps)
            value = self._modules.facts(found.path).values.get(found.name)
            without = value is not None and value.value and value.value[0] == "object" and name not in value.value[1]
            if member is not None or not without:
                return member
        return None

    def _bases(self, found: _Found) -> Iterator[_Found]:
        facts = self._modules.facts(found.path).types.get(found.name, JsType())
        for base in facts.bases:
            ref = self._modules.type_named(found.path, base)
            if ref and ref.name in self._modules.facts(ref.path).types:
                yield _Found("class", ref.path, ref.name)

    def _lineage(self, path: str, name: str, steps: int) -> Iterator[tuple[str, str, JsType]]:
        """A type, then the ones it extends, nearest first."""
        waiting, seen = [_Found("class", path, name)], set()
        while waiting and len(seen) < steps:
            found = waiting.pop(0)
            facts = self._modules.facts(found.path).types.get(found.name)
            if facts is None or found in seen:
                continue
            seen.add(found)
            yield found.path, found.name, facts
            waiting.extend(self._bases(found))


def extract_js_call_edges(
    text: str, path: str, lang: str, modules: JsModules, index: PolyglotSymbolIndex
) -> list[CallEdge]:
    tree, data = _parse_tree(text, lang)
    if tree is None:
        return []
    edges = dict.fromkeys(JsCalls(path, tree.root_node, data, modules, index).edges())
    return [CallEdge(caller, called) for caller, called in edges if caller != called]


def _uses(expr: Expr, name: str) -> bool:
    return expr == ("name", name) or any(_uses(e, name) for e in expr if isinstance(e, tuple) and e)
