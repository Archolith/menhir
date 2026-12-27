"""How often Python code uses a function's name in ways no call link shows.

Part of menhir.infrastructure.project_scanner; re-exported by that facade.

A call link needs a certain target. Without one, a function that is called on an object of unknown type,
passed as a value, called by module code or registered by a decorator looks as if nothing calls it.
Counting the uses of its name tells that apart from a function nothing mentions. A count is by name, so
it can include uses of another function with the same name.
"""

from __future__ import annotations

import ast
import builtins
import re
import sys
from collections import Counter
from collections.abc import Callable, Container, Iterable, Iterator
from dataclasses import dataclass, field

from menhir.domain.utils import symbol_structure_path
from menhir.infrastructure.project_scanner_core import CallEdge, NameUse, SymbolEntry

#: Decorators that change how a function is called, not who calls it. Any other may register it.
_PLAIN_DECORATORS = frozenset({
    "property", "cached_property", "setter", "getter", "deleter", "staticmethod", "classmethod", "abstractmethod",
    "override", "overload", "contextmanager", "asynccontextmanager", "wraps", "cache", "lru_cache",
})
_BUILTINS = frozenset(dir(builtins))
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_DEFINITIONS = (*_FUNCTIONS, ast.ClassDef)


@dataclass
class _FileNames:
    """What the names in one file can stand for."""

    functions: dict[str, set[str]]  # local name -> the project functions or classes it may be
    modules: set[str] = field(default_factory=set)  # names that only ever mean a module from outside the project
    star: bool = False  # whether a star import may give it more names

    def of(self, used: ast.expr) -> set[str]:
        """The function names *used* may stand for; none when it cannot be one of the project's."""
        if isinstance(used, ast.Name):
            found = self.functions.get(used.id)
            return found or ({used.id} if self.star and used.id not in _BUILTINS else set())
        if not isinstance(used, ast.Attribute):
            return set()
        root: ast.expr = used
        while isinstance(root, ast.Attribute):
            root = root.value
        return set() if isinstance(root, ast.Name) and root.id in self.modules else {used.attr}


def _nodes(stack: list[ast.AST], bodies: list[ast.AST] | None = None, linked: Container[int] = ()) -> Iterator[ast.AST]:
    """Every node in and under *stack*, in no particular order.

    The body of a function whose id is in *linked* goes to *bodies* instead. `ast.walk` takes about twice as long.
    """
    while stack:
        node = stack.pop()
        yield node
        if type(node) is ast.Name:
            continue
        for name in node._fields:
            value = getattr(node, name, None)
            if type(value) is list:
                target = bodies if name == "body" and bodies is not None and id(node) in linked else stack
                target.extend(item for item in value if isinstance(item, ast.AST))
            elif isinstance(value, ast.AST) and not isinstance(value, (ast.expr_context, ast.Constant)):
                stack.append(value)


def _linked_functions(tree: ast.Module) -> Iterator[ast.AST]:
    """The functions whose calls become links: those of the module and of its classes."""
    for node in tree.body:
        members = node.body if isinstance(node, ast.ClassDef) else [node]
        yield from (item for item in members if isinstance(item, _FUNCTIONS))


def is_special_name(name: str) -> bool:
    """Whether Python itself calls a method of this name, such as `__len__`."""
    return name.startswith("__") and name.endswith("__")


def _last(node: ast.expr) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    return target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")


@dataclass
class _FileReader:
    """What one file binds and reads."""

    names: _FileNames
    reads: list[ast.expr] = field(default_factory=list)
    calls: set[int] = field(default_factory=set)  # the reads that a call link can show
    bound: set[str] = field(default_factory=set)


@dataclass
class LinkedUses:
    """What drawing the links of one file says about uses."""

    unmatched: Counter[str] = field(default_factory=Counter)  # calls that got no link
    own: Counter[str] = field(default_factory=Counter)  # calls a function makes to itself


@dataclass
class FileUses:
    """The uses of names in one file."""

    names: _FileNames | None = None  # None for a file that cannot be parsed
    uses: Counter[str] = field(default_factory=Counter)
    #: Uses no call link shows: calls whose target is not certain, and uses that are not calls.
    unmatched: Counter[str] = field(default_factory=Counter)
    #: Assignments to an attribute, a use only when a property of that name has a setter.
    assigned: Counter[str] = field(default_factory=Counter)
    setters: set[str] = field(default_factory=set)
    #: First name of each absolute import -> whether it may be in the project.
    inside: dict[str, bool] = field(default_factory=dict)


class _UsesReader:
    """Counts the uses of names in one file."""

    def __init__(self, is_inside: Callable[[str], bool]) -> None:
        self._inside = is_inside
        self.found = FileUses()

    def read(self, tree: ast.Module) -> FileUses:
        """Count every use of a name in one file."""
        names = _FileNames({node.name: {node.name} for node in tree.body if isinstance(node, _DEFINITIONS)})
        found = _FileReader(names)
        bodies: list[ast.AST] = []
        for node in _nodes([tree], bodies, {id(function) for function in _linked_functions(tree)}):
            self._read(node, found)
        # Calls outside those functions, such as in module code or a decorator, get no link.
        found.calls.clear()
        for node in _nodes(bodies):
            self._read(node, found)
        names.modules -= found.bound | names.functions.keys()
        self.found.names = names
        for read in found.reads:
            for name in names.of(read):
                self.found.uses[name] += 1
                self.found.unmatched[name] += id(read) not in found.calls
        return self.found

    def read_text(self, text: str) -> FileUses:
        """Count each word of a file that cannot be parsed once, so nothing in it looks unused."""
        for word in set(re.findall(r"[^\W\d]\w*", text)):
            self._add_value(word)
        return self.found

    def _read(self, node: ast.AST, found: _FileReader) -> None:
        kind = type(node)
        if kind is ast.Name or kind is ast.Attribute:
            if type(node.ctx) is ast.Load:
                found.reads.append(node)
            elif kind is ast.Name:
                found.bound.add(node.id)
            else:
                self.found.assigned[node.attr] += 1
        elif kind is ast.Call:
            found.calls.add(id(node.func))
            # `getattr(x, "name")` is a use that shows no name.
            if _last(node) == "getattr" and len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                self._add_value(str(node.args[1].value))
        elif kind is ast.arg:
            found.bound.add(node.arg)
        elif kind is ast.Import or kind is ast.ImportFrom:
            self._add_import(node, found)
        elif kind in _DEFINITIONS:
            self._add_definition(node, found)

    def _add_definition(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, found: _FileReader) -> None:
        found.bound.add(node.name)
        if isinstance(node, ast.ClassDef):
            self._add_class_body(node)
            return
        decorators = {_last(d) for d in node.decorator_list}
        if decorators & {"setter", "deleter"}:
            self.found.setters.add(node.name)
        if decorators - _PLAIN_DECORATORS:
            self._add_value(node.name)

    def _add_value(self, name: str) -> None:
        self.found.uses[name] += 1
        self.found.unmatched[name] += 1

    def _add_class_body(self, node: ast.ClassDef) -> None:
        """Count the methods a class body uses by their bare name, as in `size = property(_get_size)`."""
        methods = {item.name for item in node.body if isinstance(item, _DEFINITIONS)}
        for item in node.body:
            if not isinstance(item, _DEFINITIONS):
                for inner in _nodes([item]):
                    if isinstance(inner, ast.Name) and inner.id in methods and isinstance(inner.ctx, ast.Load):
                        self._add_value(inner.id)

    def _add_import(self, node: ast.Import | ast.ImportFrom, found: _FileReader) -> None:
        """Sort what one statement imports."""
        if isinstance(node, ast.Import):
            for alias in node.names:
                names = found.bound if self._is_inside(alias.name) else found.names.modules
                names.add(alias.asname or alias.name.split(".")[0])
        elif node.level or self._is_inside(node.module or ""):
            for alias in node.names:
                found.names.functions.setdefault(alias.asname or alias.name, set()).add(alias.name)
                found.names.star |= alias.name == "*"
        else:
            # What a library gives may hold the project's own objects, as `current_user` does.
            found.bound.update(alias.asname or alias.name for alias in node.names)

    def _is_inside(self, module: str) -> bool:
        first = module.split(".")[0]
        return self.found.inside.setdefault(first, self._inside(first))


class PyNameUses:
    """Counts the uses of function names while the project's Python files are read.

    When in doubt a use counts: a count that is too high costs a search, one that misses a use makes live
    code look unused.
    """

    def __init__(self, paths: Iterable[str]) -> None:
        paths = set(paths)
        #: Every folder and file name in the project. An import that starts with none of them is from
        #: outside; one that does may be the project's, also when a script puts its folder on `sys.path`.
        self._inside = {part.removesuffix(".py") for path in paths for part in path.split("/")}
        #: The root is itself a package, whose name the files under it do not tell.
        self._is_package = "__init__.py" in paths
        self._files: dict[str, _FileNames] = {}
        self.uses: Counter[str] = Counter()
        self.unmatched: Counter[str] = Counter()
        self._assigned: Counter[str] = Counter()
        self._setters: set[str] = set()
        #: What drawing the links of the current file changed.
        self.linked = LinkedUses()

    def read(self, tree: ast.Module | None, text: str) -> FileUses:
        """The uses in one file; *tree* is None when it cannot be parsed."""
        reader = _UsesReader(self._is_inside)
        return reader.read_text(text) if tree is None else reader.read(tree)

    def still_hold(self, found: FileUses) -> bool:
        """Whether every import in the file is still inside or outside the project, as when it was read."""
        return all(self._is_inside(first) == inside for first, inside in found.inside.items())

    def add(self, path: str, found: FileUses) -> None:
        if found.names is not None:
            self._files[path] = found.names
        self.uses.update(found.uses)
        self.unmatched.update(found.unmatched)
        self._assigned.update(found.assigned)
        self._setters |= found.setters

    def add_unmatched(self, path: str, called: ast.expr) -> None:
        """Count a call to *called* that gets no link."""
        if path in self._files:
            self.linked.unmatched.update(self._files[path].of(called))

    def drop_own_call(self, path: str, called: ast.expr, name: str) -> None:
        """Take back the count of a call the function *name* makes to itself."""
        if path in self._files and name in self._files[path].of(called):
            self.linked.own[name] += 1

    def add_linked(self, linked: LinkedUses) -> None:
        self.unmatched.update(linked.unmatched)
        self.uses.subtract(linked.own)

    def _is_inside(self, first: str) -> bool:
        return first in self._inside or (self._is_package and first not in sys.stdlib_module_names)

    def rows(
        self, symbols: Iterable[SymbolEntry], call_edges: Iterable[CallEdge], test_files: set[str]
    ) -> list[NameUse]:
        """The names a reader needs: functions outside *test_files* that lack a caller or have unmatched uses.

        *symbols* are Python ones. A function with no caller and no row is one whose name nothing uses.
        """
        for name in self._setters:
            self.uses[name] += self._assigned[name]
            self.unmatched[name] += self._assigned[name]
        self._setters.clear()
        called = {edge.callee_path for edge in call_edges}
        names: set[str] = set()
        for symbol in symbols:
            name = symbol.name
            if symbol.kind == "class" or is_special_name(name) or symbol.file_path in test_files:
                continue
            path = symbol_structure_path(symbol.file_path, name, symbol.parent)
            if self.uses[name] > 0 and (self.unmatched[name] or path not in called):
                names.add(name)
        return [NameUse(name, self.uses[name], self.unmatched[name]) for name in sorted(names)]
