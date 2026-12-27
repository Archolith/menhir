"""Python call links: which function, method or class each function calls.

Part of menhir.infrastructure.project_scanner; re-exported by that facade.

Two reads of each file. The first keeps what other files need to know about it: its imports, functions,
classes and the expressions that give a name or attribute its type. The second resolves the calls in
each function against that. A call whose target is not certain gets no link: nothing is matched by name
alone, and a name bound in two ways that disagree has no type.
A value annotated as a project class or something else (`Store | dict`) counts as the project class.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from menhir.infrastructure.project_scanner_core import CallEdge, _read_text_for_scan
from menhir.infrastructure.project_scanner_imports import _parse_python, _PyImport, _PyModuleIndex
from menhir.infrastructure.project_scanner_name_uses import FileUses, LinkedUses, PyNameUses

_FunctionNode = ast.FunctionDef | ast.AsyncFunctionDef
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_SCOPES = (*_FUNCTIONS, ast.ClassDef)
_LEAVES = (ast.Name, ast.Constant, ast.expr_context, ast.operator, ast.unaryop, ast.boolop)

#: Base classes from outside the project that define no method a project class could be calling.
_PLAIN_BASES = frozenset({"object", "Generic", "Protocol", "ABC", "NamedTuple", "TypedDict"})
_PROPERTIES = frozenset({"property", "cached_property"})
_ACCESSORS = frozenset({"setter", "deleter", "getter"})
_CONTEXT_MANAGERS = frozenset({"contextmanager", "asynccontextmanager"})
#: Annotations that say how a value is held, not what it is.
_WRAPPERS = frozenset({"Optional", "Annotated", "Final", "ClassVar", "Required", "NotRequired"})
_ITERATORS = frozenset({"Iterator", "AsyncIterator", "Generator", "AsyncGenerator", "Iterable"})
_MAX_CALLS_PER_SYMBOL = 100  # max resolved calls tracked per function/method
#: Longest chain of re-exports, base classes or typed attributes followed for one name.
_MAX_DEPTH = 40


class _Ref(NamedTuple):
    """What an expression stands for. *kind* is module, function, class, instance or super."""

    kind: str
    path: str
    name: str = ""
    parent: str = ""  # the class that defines a method
    receiver: _ClassKey | None = None  # the class it was looked up on, for `-> Self`


#: The value of a name: what it stands for, or None when it is bound to something not known.
_Env = dict[str, _Ref | None]


#: (file, class name)
_ClassKey = tuple[str, str]


#: (target, whether the expression is an annotation, the expression or `with` item that gives its type)
_Assignment = tuple[ast.expr, bool, ast.expr | ast.withitem]
_UNKNOWN = ast.Constant(...)
_SUPER = "super()"  # not a name, so it cannot clash with one


class _Value(NamedTuple):
    """What gives a name its type."""

    annotation: bool
    expression: ast.expr | ast.withitem


class _ImportedName(NamedTuple):
    statement: ast.Import | ast.ImportFrom
    alias: ast.alias


#: ((file, class, name) of a project symbol, the expression that calls it)
_Call = tuple[tuple[str, str, str], ast.expr]
#: What a name is bound to; None is something not known.
_Binding = _Value | _ImportedName | None


@dataclass
class _FunctionFacts:
    returns: ast.expr | None
    decorators: frozenset[str]
    is_async: bool = False


@dataclass
class _ClassFacts:
    bases: list[ast.expr]
    methods: dict[str, _FunctionFacts] = field(default_factory=dict)
    #: Attribute -> what gives it a type: (method it is assigned in or None, annotation?, expression).
    attributes: dict[str, list[tuple[_FunctionNode | None, bool, ast.expr | ast.withitem]]] = field(default_factory=dict)


@dataclass
class _ModuleFacts:
    functions: dict[str, _FunctionFacts] = field(default_factory=dict)
    classes: dict[str, _ClassFacts] = field(default_factory=dict)
    #: Imported name -> the statements that bind it.
    imports: dict[str, list[_ImportedName]] = field(default_factory=dict)
    stars: list[ast.ImportFrom] = field(default_factory=list)
    exports: frozenset[str] | None = None  # a literal `__all__`
    #: Module variable -> one entry per assignment.
    variables: dict[str, list[_Value]] = field(default_factory=dict)


def _last_name(node: ast.AST) -> str:
    """`c` for `a.b.c`, and `a` for `a`."""
    return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")


def _function_facts(node: _FunctionNode) -> _FunctionFacts:
    return _FunctionFacts(node.returns, _decorator_names(node), isinstance(node, ast.AsyncFunctionDef))


def _decorator_names(node: _FunctionNode) -> frozenset[str]:
    return frozenset(_last_name(d.func if isinstance(d, ast.Call) else d) for d in node.decorator_list)


def _within(body: Iterable[ast.AST], *, stop: tuple[type, ...] = _SCOPES) -> Iterator[ast.AST]:
    """The nodes under *body* in source order, without plain names, constants and operators.

    A *stop* node is yielded but not entered.
    """
    stack = list(body)[::-1]
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, stop):
            continue
        children: list[ast.AST] = []
        for name in node._fields:
            value = getattr(node, name, None)
            if isinstance(value, list):
                children.extend(item for item in value if isinstance(item, ast.AST))
            elif isinstance(value, ast.AST) and not isinstance(value, _LEAVES):
                children.append(value)
        stack.extend(reversed(children))


def _assignments(node: ast.AST) -> Iterator[_Assignment]:
    """What *node* assigns, one row per name or attribute."""
    pairs: list[tuple[ast.expr, ast.expr | ast.withitem]] = []
    if isinstance(node, ast.AnnAssign):
        yield node.target, True, node.annotation
    elif isinstance(node, ast.Assign):
        pairs = [(target, node.value) for target in node.targets]
    elif isinstance(node, ast.NamedExpr):
        pairs = [(node.target, node.value)]
    elif isinstance(node, ast.withitem) and node.optional_vars is not None:
        pairs = [(node.optional_vars, node)]
    elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension, ast.AugAssign)):
        pairs = [(node.target, _UNKNOWN)]
    for target, value in pairs:
        if isinstance(target, (ast.Name, ast.Attribute)):
            yield target, False, value
        else:  # unpacked: which part each name gets is not known
            for part in ast.walk(target):
                if isinstance(part, (ast.Name, ast.Attribute)) and isinstance(part.ctx, ast.Store):
                    yield part, False, _UNKNOWN


def _module_facts(tree: ast.Module, text: str) -> _ModuleFacts:
    """What other files need to know about one file. Keeps only the nodes that carry a type."""
    facts = _ModuleFacts()
    for node in tree.body:
        if isinstance(node, _FUNCTIONS):
            facts.functions[node.name] = _function_facts(node)
        elif isinstance(node, ast.ClassDef):
            facts.classes[node.name] = _class_facts(node)
    for name, binding in _bindings(_statement_nodes(tree.body)):
        if binding is None:  # a definition under `if` or `try`, or the name of an exception
            if name not in facts.functions and name not in facts.classes:
                facts.variables.setdefault(name, []).append(_Value(False, _UNKNOWN))
        elif isinstance(binding, _ImportedName):
            facts.imports.setdefault(name, []).append(binding)
        else:
            facts.variables.setdefault(name, []).append(binding)
    facts.stars = [
        node for node in _within(tree.body)
        if isinstance(node, ast.ImportFrom) and any(alias.name == "*" for alias in node.names)
    ]
    if "global " in text:  # most files have none, and this reads every function
        for name, annotation, value in _global_assignments(tree):
            facts.variables.setdefault(name, []).append(_Value(annotation, value))
    facts.exports = _literal_exports([value for _annotation, value in facts.variables.get("__all__", [])])
    return facts


def _literal_exports(values: list[ast.expr | ast.withitem]) -> frozenset[str] | None:
    """The names in `__all__`, when it is set once to a plain list."""
    if len(values) != 1 or not isinstance(values[0], (ast.List, ast.Tuple)):
        return None
    return frozenset(e.value for e in values[0].elts if isinstance(e, ast.Constant) and isinstance(e.value, str))


def _statement_nodes(body: list[ast.stmt]) -> list[ast.AST]:
    """The nodes that can bind a name in a module or class body: lambdas and comprehensions have their own."""
    nodes = _within(body, stop=(*_SCOPES, ast.Lambda, ast.comprehension))
    return [node for node in nodes if not isinstance(node, ast.comprehension)]


def _global_assignments(tree: ast.Module) -> Iterator[tuple[str, bool, ast.expr | ast.withitem]]:
    """What functions assign to module variables through a `global` statement."""
    for function in ast.walk(tree):
        if not isinstance(function, _FUNCTIONS):
            continue
        body = list(_within(function.body))
        names = {name for node in body if isinstance(node, ast.Global) for name in node.names}
        if not names:
            continue
        local = {a.arg for a in ast.walk(function.args) if isinstance(a, ast.arg)}
        local |= {name for name, _binding in _bindings(body)} - names
        for target, annotation, value in (row for node in body for row in _assignments(node)):
            if isinstance(target, ast.Name) and target.id in names:
                # The value is read as module code, so a local name in it stands for nothing.
                source = value.func if isinstance(value, ast.Call) else value
                known = annotation or not any(isinstance(n, ast.Name) and n.id in local for n in ast.walk(source))
                yield target.id, annotation, value if known else _UNKNOWN


def _class_facts(node: ast.ClassDef) -> _ClassFacts:
    facts = _ClassFacts(bases=[b.value if isinstance(b, ast.Subscript) else b for b in node.bases])
    for item in node.body:
        if isinstance(item, _FUNCTIONS):
            method = _function_facts(item)
            if not method.decorators & _ACCESSORS:  # `@x.setter` repeats the property's name
                facts.methods[item.name] = method
            for name, annotation, value in _self_assignments(item.body):
                facts.attributes.setdefault(name, []).append((item, annotation, value))
    for name, binding in _bindings(_statement_nodes(node.body)):
        if isinstance(binding, _Value):
            facts.attributes.setdefault(name, []).append((None, binding.annotation, binding.expression))
        elif name not in facts.methods:  # a method under `if`, a class in the class, an import
            facts.attributes.setdefault(name, []).append((None, False, _UNKNOWN))
    return facts


def _self_assignments(
    body: Iterable[ast.AST], *, nested: bool = False
) -> Iterator[tuple[str, bool, ast.expr | ast.withitem]]:
    """What a method assigns to attributes of `self`; a nested function's values are not known."""
    for node in _within(body):
        if isinstance(node, _FUNCTIONS) and not any(a.arg == "self" for a in ast.walk(node.args) if isinstance(a, ast.arg)):
            yield from _self_assignments(node.body, nested=True)
        for target, annotation, value in _assignments(node):
            if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
                yield target.attr, annotation, _UNKNOWN if nested and not annotation else value


def _local_name(node: ast.Import | ast.ImportFrom, alias: ast.alias) -> str:
    if alias.asname:
        return alias.asname
    return alias.name.split(".")[0] if isinstance(node, ast.Import) else alias.name


def _bindings(body: list[ast.AST]) -> Iterator[tuple[str, _Binding]]:
    """Each name a function's *body* binds and what gives it a value, in source order."""
    for node in body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            yield from ((_local_name(node, alias), _ImportedName(node, alias)) for alias in node.names)
        elif isinstance(node, ast.arg):  # a lambda's parameter
            yield node.arg, None
        elif isinstance(node, (*_SCOPES, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            yield node.name, None  # a nested definition is not a symbol
        elif isinstance(node, ast.MatchMapping) and node.rest:
            yield node.rest, None
        elif isinstance(node, ast.Nonlocal):  # another function assigns it too
            yield from ((name, None) for name in node.names)
        for target, annotation, value in _assignments(node):
            if isinstance(target, ast.Name):
                yield target.id, _Value(annotation, value)


def _is_none(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _says_nothing(binding: _Binding) -> bool:
    """`x = None` leaves the type of x to its other values."""
    return isinstance(binding, _Value) and not binding.annotation and _is_none(binding.expression)


def _merge_orders(orders: list[list[_ClassKey | None]]) -> list[_ClassKey | None] | None:
    """Python's C3 merge of the bases' orders up to the first unknown class, or None if they conflict."""
    merged: list[_ClassKey | None] = []
    while orders := [order for order in orders if order]:
        for order in orders:
            head = order[0]
            if head is None or not any(head in other[1:] for other in orders):
                break
        else:
            return None
        merged.append(head)
        if head is None:
            return merged
        orders = [order[1:] if order[0] == head else order for order in orders]
    return merged


class _Modules(dict[str, "_ModuleFacts"]):
    """The files that were read, each with its definitions once they are needed."""

    def __init__(self) -> None:
        super().__init__()
        self.later: dict[str, Callable[[], _ModuleFacts]] = {}

    def __contains__(self, path: object) -> bool:
        return path in self.later

    def __missing__(self, path: str) -> _ModuleFacts:
        found = self[path] = self.later[path]()
        return found


class _PyCallResolver:
    """Resolves names, attributes and calls across the project's Python files."""

    def __init__(self, index: _PyModuleIndex) -> None:
        self._index = index
        self.index = index
        self._modules = _Modules()
        self.imports: dict[str, list[_PyImport]] = {}
        self.name_uses = PyNameUses(index.paths)
        self._members: dict[tuple[str, str], _Ref | None] = {}
        self._orders: dict[_ClassKey, list[_ClassKey | None]] = {}
        self._attribute_types: dict[tuple[str, str, str], _Ref | None] = {}
        self._method_scopes: dict[int, _Env] = {}
        self._unfinished: set[int] = set()  # methods whose scope is being built
        self._partial_reads = 0  # how often an unfinished scope was used
        self._partial_types: dict[tuple[str, str, str], _Ref | None] = {}  # decided from one, until it is done
        self._depth = 0

    def add(self, path: str, uses: FileUses, facts: Callable[[], _ModuleFacts]) -> None:
        """Add a file that was read; *facts* gives its definitions, once something asks for them."""
        self.name_uses.add(path, uses)
        if uses.names is not None:
            self._modules.later[path] = facts

    @staticmethod
    def facts_in(tree: ast.Module, text: str) -> _ModuleFacts:
        return _module_facts(tree, text)

    def facts_of(self, path: str) -> object:
        """What *path* defines, for comparing; None when it could not be parsed."""
        return self._modules[path] if path in self._modules else None

    # --- names ------------------------------------------------------------------------------------

    def _imported(self, path: str, node: ast.Import | ast.ImportFrom, alias: ast.alias) -> _Ref | None:
        """What one name of an import statement in the file *path* stands for."""
        if isinstance(node, ast.Import):
            target = self._index.exact(alias.name if alias.asname else _local_name(node, alias), path)
            return _Ref("module", target) if target else None
        owner = self._import_owner(path, node)
        if owner and owner != path and self._binds(owner, alias.name):
            return self.member(owner, alias.name)
        if node.level:
            base = self._index.relative_base(path, node.level, node.module or "")
            if base is None:
                return None
            module = self._index.file_at(f"{base}/{alias.name}" if base else alias.name)
        else:
            module = self._index.exact(f"{node.module}.{alias.name}", path)
        return _Ref("module", module) if module else None

    def _import_owner(self, path: str, node: ast.ImportFrom) -> str | None:
        if not node.level:
            return self._index.exact(node.module or "", path)
        base = self._index.relative_base(path, node.level, node.module or "")
        return None if base is None else self._index.file_at(base)

    def member(self, path: str, name: str) -> _Ref | None:
        """What *name* means at the top level of the file *path*, following re-exports."""
        if path not in self._modules:
            return None
        key = (path, name)
        if key not in self._members:
            if self._depth > _MAX_DEPTH:
                return None
            self._members[key] = None  # a cycle stands for nothing
            self._depth += 1
            self._members[key] = self._member(path, name, self._modules[path])
            self._depth -= 1
        return self._members[key]

    def _member(self, path: str, name: str, facts: _ModuleFacts) -> _Ref | None:
        bindings = [
            self._bound(path, binding, {})
            for binding in (*facts.imports.get(name, ()), *facts.variables.get(name, ())) if not _says_nothing(binding)
        ]
        if name in facts.functions or name in facts.classes:
            own = _Ref("function" if name in facts.functions else "class", path, name)
            # `f = wrap(f)` and an outside import that may replace it still mean this one.
            return own if set(bindings) <= {own, None} else None
        if bindings:
            return self._agreed(bindings)
        if name in facts.variables:
            return None
        if owner := self._star_owner(path, name, {path}):
            return self.member(owner, name)
        if path.endswith("/__init__.py"):
            module = self._index.file_at(f"{path[: -len('/__init__.py')]}/{name}")
            return _Ref("module", module) if module else None
        return None

    def _star_owner(self, path: str, name: str, visited: set[str]) -> str | None:
        """The file that gives *name* to *path* through star imports: the last one that exports it."""
        for star in reversed(self._modules[path].stars):
            owner = self._import_owner(path, star)
            if owner is None or owner in visited or owner not in self._modules:
                continue
            visited.add(owner)
            exports = self._modules[owner].exports
            if name.startswith("_") if exports is None else name not in exports:
                continue
            found = owner if self._assigns(owner, name) else self._star_owner(owner, name, visited)
            if found:
                return found
        return None

    def _assigns(self, path: str, name: str) -> bool:
        facts = self._modules[path]
        return any(name in bound for bound in (facts.functions, facts.classes, facts.imports, facts.variables))

    def _binds(self, path: str, name: str) -> bool:
        """Whether the file *path* gives *name* a value at its top level, known or not."""
        return path in self._modules and (
            self._assigns(path, name) or self._star_owner(path, name, {path}) is not None
        )

    @staticmethod
    def _agreed(refs: Iterable[_Ref | None]) -> _Ref | None:
        """The one thing *refs* all stand for, or None when any is unknown or two differ."""
        distinct = set(refs)
        return distinct.pop() if len(distinct) == 1 else None

    # --- types ------------------------------------------------------------------------------------

    def annotated(self, path: str, node: ast.AST | None, receiver: _ClassKey | None = None) -> _Ref | None:
        """An instance of the project class an annotation names, if it names exactly one."""
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            tree = _parse_python(node.value.strip())
            node = tree.body[0].value if tree and tree.body and isinstance(tree.body[0], ast.Expr) else None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            known = {self.annotated(path, side, receiver) for side in (node.left, node.right)} - {None}
            return known.pop() if len(known) == 1 else None
        if isinstance(node, ast.Subscript):
            held, inner = _last_name(node.value), node.slice
            if held == "Union" and isinstance(inner, ast.Tuple):
                known = {self.annotated(path, side, receiver) for side in inner.elts} - {None}
                return known.pop() if len(known) == 1 else None
            if held in _WRAPPERS:
                first = inner.elts[0] if isinstance(inner, ast.Tuple) and inner.elts else inner
                return self.annotated(path, first, receiver)
            node = node.value  # a generic class: Store[int]
        if isinstance(node, ast.Name) and node.id == "Self" and receiver:
            return _Ref("instance", *receiver)
        if not isinstance(node, (ast.Name, ast.Attribute)):
            return None
        ref = self.value(path, node, {})
        return _Ref("instance", ref.path, ref.name) if ref and ref.kind == "class" else None

    def value(self, path: str, node: ast.expr | ast.withitem, env: _Env) -> _Ref | None:
        """What the expression *node* in the file *path* stands for, given the local names *env*."""
        if self._depth > _MAX_DEPTH:
            return None
        self._depth += 1
        try:
            if isinstance(node, ast.Name):
                return env[node.id] if node.id in env else self.member(path, node.id)
            if isinstance(node, ast.Attribute):
                owner = self.value(path, node.value, env)
                return self._attribute(owner, node.attr) if owner else None
            if isinstance(node, ast.Call):
                return self._result(path, node, env)
            if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
                return self._result(path, node.value, env, awaited=True)
            if isinstance(node, (ast.Await, ast.NamedExpr)):
                return self.value(path, node.value, env)
            if isinstance(node, ast.withitem):
                return self._entered(path, node.context_expr, env)
            choices: list[ast.expr] = []
            if isinstance(node, ast.IfExp):
                choices = [node.body, node.orelse]
            elif isinstance(node, ast.BoolOp):
                choices = node.values
            return self._agreed(self.value(path, choice, env) for choice in choices if not _is_none(choice))
        finally:
            self._depth -= 1

    def _result(self, path: str, node: ast.Call, env: _Env, *, awaited: bool = False) -> _Ref | None:
        """What a call returns."""
        if isinstance(node.func, ast.Name) and node.func.id == "super" and not node.args:
            own = env.get(_SUPER)
            return _Ref("super", own.path, own.name) if own else None
        callee = self.value(path, node.func, env)
        if callee is None:
            return None
        if callee.kind == "class":
            return _Ref("instance", callee.path, callee.name)
        if callee.kind != "function":
            return None
        facts = self._function(callee)
        if facts is None or (facts.is_async and not awaited):
            return None  # not awaited, it is a coroutine
        return self.annotated(callee.path, facts.returns, callee.receiver)

    def _function(self, ref: _Ref) -> _FunctionFacts | None:
        module = self._modules[ref.path]
        return module.classes[ref.parent].methods.get(ref.name) if ref.parent else module.functions.get(ref.name)

    def _attribute(self, owner: _Ref, name: str) -> _Ref | None:
        """The method or typed attribute *name* of what *owner* stands for."""
        if owner.kind == "module":
            return self.member(owner.path, name)
        if owner.kind == "function":
            return None
        receiver = (owner.path, owner.name)
        for place, key in enumerate(self._lookup_order(receiver)):
            if key is None:
                return None  # a class from outside the project may define it first
            if owner.kind == "super" and place == 0:
                continue
            path, class_name = key
            facts = self._modules[path].classes.get(class_name)
            if facts is None:
                return None  # the file changed between the two reads
            if name in facts.methods:
                return self._method(_Ref("function", path, name, class_name, receiver), facts, owner)
            if name in facts.attributes:
                return self._attribute_type(path, class_name, name, facts)
        return None

    def _method(self, method: _Ref, facts: _ClassFacts, owner: _Ref) -> _Ref | None:
        """What *method* gives when read from *owner*: itself, or a property's value."""
        found = facts.methods[method.name]
        if found.decorators & _PROPERTIES and owner.kind != "class":
            return self.annotated(method.path, found.returns, method.receiver)
        # `self.f = ...` replaces the method.
        replaced = any(assigned_in for assigned_in, _annotation, _value in facts.attributes.get(method.name, ()))
        return None if replaced else method

    def _lookup_order(self, key: _ClassKey) -> list[_ClassKey | None]:
        """The class and its bases in Python's method resolution order; None is a class not known."""
        if key not in self._orders:
            self._orders[key] = [key, None]  # a cycle, or bases Python would refuse to order
            path, name = key
            bases: list[_ClassKey | None] = []
            facts = self._modules[path].classes.get(name)
            for base in facts.bases if facts else ():
                ref = self.value(path, base, {})
                if ref and ref.kind == "class":
                    bases.append((ref.path, ref.name))
                elif _last_name(base) not in _PLAIN_BASES:
                    bases.append(None)
            merged = _merge_orders([*(self._lookup_order(b) if b else [None] for b in bases), bases])
            if facts and merged is not None:
                self._orders[key] = [key, *merged]
        return self._orders[key]

    def _attribute_type(self, path: str, owner: str, name: str, facts: _ClassFacts) -> _Ref | None:
        key = (path, owner, name)
        if key not in self._attribute_types:
            if key in self._partial_types:
                return self._partial_types[key]
            self._attribute_types[key] = None  # a cycle has no type
            members: _Env = dict.fromkeys(facts.attributes)
            members.update({m: _Ref("function", path, m, owner, (path, owner)) for m in facts.methods})
            partial_reads = self._partial_reads
            found = self._agreed(
                self.annotated(path, node, (path, owner)) if annotation
                else self.value(path, node, self._method_scope(path, method, owner) if method else members)
                for method, annotation, node in facts.attributes[name] if annotation or not _is_none(node)
            )
            if partial_reads != self._partial_reads:
                del self._attribute_types[key]  # decide again once the method's names are known
                self._partial_types[key] = found
                return found
            self._attribute_types[key] = found
        return self._attribute_types[key]

    def _method_scope(self, path: str, method: _FunctionNode, owner: str) -> _Env:
        key = id(method)
        if key in self._unfinished:
            self._partial_reads += 1
        elif key not in self._method_scopes:
            self._unfinished.add(key)
            self._method_scopes[key] = env = {}
            self.scope(path, method, owner, list(_within(method.body)), env)
            self._unfinished.remove(key)
            if not self._unfinished:
                self._partial_types.clear()
        return self._method_scopes[key]

    # --- function scopes --------------------------------------------------------------------------

    def scope(
        self, path: str, node: _FunctionNode, owner: str | None, body: list[ast.AST], env: _Env
    ) -> _Env:
        """Add the local names of a function to *env*: parameters, imports and what its *body* assigns.

        A name keeps a type only when every binding of it in the function agrees; None is not counted.
        """
        arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
        for extra in (node.args.vararg, node.args.kwarg):
            if extra:
                env[extra.arg] = None
        for argument in arguments:
            env[argument.arg] = self.annotated(path, argument.annotation, (path, owner) if owner else None)
        first = arguments[0].arg if arguments and owner else ""
        if owner and first in ("self", "cls") and "staticmethod" not in _decorator_names(node):
            env[first] = _Ref("instance" if first == "self" else "class", path, owner)
        env[_SUPER] = env[first] if first in ("self", "cls") else None  # a nested function has its own
        seen: dict[str, set[_Ref | None]] = {argument.arg: {env[argument.arg]} for argument in arguments}
        seen.update({extra.arg: {None} for extra in (node.args.vararg, node.args.kwarg) if extra})
        shared = {name for n in body if isinstance(n, ast.Global) for name in n.names}
        bindings = [(name, binding) for name, binding in _bindings(body) if name not in shared]
        bindings += [
            (name, None) for inner in body if isinstance(inner, _FUNCTIONS)
            for n in ast.walk(inner) if isinstance(n, ast.Nonlocal) for name in n.names
        ]
        # Until it is bound, a local name still hides a module's.
        env.update({name: None for name, _binding in bindings if name not in seen})
        for name, binding in bindings:
            if _says_nothing(binding):
                continue
            seen.setdefault(name, set()).add(self._bound(path, binding, env))
            env[name] = next(iter(seen[name])) if len(seen[name]) == 1 else None
        return env

    def _bound(self, path: str, binding: _Binding, env: _Env) -> _Ref | None:
        if isinstance(binding, _ImportedName):
            return self._imported(path, binding.statement, binding.alias)
        if binding is None:
            return None
        if binding.annotation:
            return self.annotated(path, binding.expression)
        return self.value(path, binding.expression, env)

    def _entered(self, path: str, node: ast.expr, env: _Env) -> _Ref | None:
        """What `with node as x` gives x."""
        if isinstance(node, ast.Call):
            callee = self.value(path, node.func, env)
            facts = self._function(callee) if callee and callee.kind == "function" else None
            if callee and facts and facts.decorators & _CONTEXT_MANAGERS:
                returns = facts.returns
                if not isinstance(returns, ast.Subscript):
                    return None
                item = returns.slice
                first = item.elts[0] if isinstance(item, ast.Tuple) and item.elts else item
                return self.annotated(callee.path, first, callee.receiver) if _last_name(returns.value) in _ITERATORS else None
        manager = self.value(path, node, env)
        if manager is None or manager.kind != "instance":
            return None
        for name in ("__enter__", "__aenter__"):
            enter = self._attribute(manager, name)
            if enter and enter.kind == "function" and (facts := self._function(enter)):
                return self.annotated(enter.path, facts.returns, enter.receiver)
        return None

    # --- calls ------------------------------------------------------------------------------------

    def calls(self, path: str, node: _FunctionNode, owner: str | None) -> Iterator[_Call]:
        """Every call *node* makes to a project symbol, in source order.

        A function or class defined inside *node* is not a symbol, so its calls count as calls of *node* (#1353).
        """
        body = list(_within(node.body))
        yield from self._calls_in(path, body, self.scope(path, node, owner, body, {}))

    def _calls_in(self, path: str, nodes: Iterable[ast.AST], env: _Env) -> Iterator[_Call]:
        for inner in nodes:
            if isinstance(inner, _FUNCTIONS):
                # Its decorators and defaults run here, its body in a scope of its own.
                yield from self._calls_in(path, _within(_outside_body(inner)), env)
                body = list(_within(inner.body))
                yield from self._calls_in(path, body, self.scope(path, inner, None, body, dict(env)))
            elif isinstance(inner, ast.ClassDef):
                yield from self._calls_in(path, _within(ast.iter_child_nodes(inner)), env)
            elif isinstance(inner, ast.Call):
                callee = self.value(path, inner.func, env)
                if callee and callee.kind in ("function", "class"):
                    yield (callee.path, callee.parent, callee.name), inner.func
                elif callee is None:
                    self.name_uses.add_unmatched(path, inner.func)

    def edges(self, source: Path, path: str, symbols: dict[tuple[str, str, str], str]) -> list[CallEdge]:
        """CALLS edges out of one file between the project's *symbols*, (file, class, name) -> symbol path."""
        if not source.is_file():
            raise FileNotFoundError(source)
        tree = _parse_python(_read_text_for_scan(source))
        if tree is None:
            return []
        if path not in self._modules:
            raise FileNotFoundError(f"{path} could not be read when its definitions were collected")
        found: dict[str, dict[str, None]] = {}
        for node, owner in _symbol_functions(tree):
            caller = symbols.get((path, owner or "", node.name))
            if caller is None:
                continue
            # The cap bounds distinct callees, not call sites: 131 calls to one helper are one edge.
            callees = found.setdefault(caller, {})  # a property and its setter are one symbol
            for target, called in self.calls(path, node, owner):
                callee = symbols.get(target)
                if callee == caller:
                    self.name_uses.drop_own_call(path, called, node.name)
                elif callee in callees or (callee and len(callees) < _MAX_CALLS_PER_SYMBOL):
                    callees[callee] = None
                else:
                    self.name_uses.add_unmatched(path, called)
        return [CallEdge(caller_path=caller, callee_path=callee) for caller in found for callee in found[caller]]

    def linked_uses(self) -> LinkedUses:
        """What the links drawn since the last call say about uses, counted now."""
        linked, self.name_uses.linked = self.name_uses.linked, LinkedUses()
        self.name_uses.add_linked(linked)
        return linked


def _outside_body(node: _FunctionNode) -> list[ast.expr]:
    return [*node.decorator_list, *node.args.defaults, *(d for d in node.args.kw_defaults if d)]


def _symbol_functions(tree: ast.Module) -> Iterator[tuple[_FunctionNode, str | None]]:
    for node in tree.body:
        if isinstance(node, _FUNCTIONS):
            yield node, None
        elif isinstance(node, ast.ClassDef):
            yield from ((item, node.name) for item in node.body if isinstance(item, _FUNCTIONS))
