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
from collections import Counter
from collections.abc import Iterable, Iterator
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


@dataclass(frozen=True)
class _FileNames:
    """What the names in one file can stand for."""

    functions: dict[str, str]  # local name -> the project function or class name it may be
    outside: frozenset[str]  # names that only ever mean something imported from outside the project
    star: frozenset[str] | None  # names bound here, in a file with a star import from the project

    def of(self, func: ast.expr) -> str | None:
        """The function name *func* uses, or None when it cannot be one of the project's."""
        if isinstance(func, ast.Name):
            if self.star is not None and func.id not in self.star and func.id not in _BUILTINS:
                return func.id
            return self.functions.get(func.id)
        if not isinstance(func, ast.Attribute):
            return None
        root: ast.expr = func
        while isinstance(root, ast.Attribute):
            root = root.value
        return None if isinstance(root, ast.Name) and root.id in self.outside else func.attr


def _nodes(stack: list[ast.AST], functions: list[ast.AST] | None = None) -> Iterator[ast.AST]:
    """Every node in and under *stack*, in no particular order.

    With *functions*, what is inside a function goes there instead. `ast.walk` takes about twice as long.
    """
    while stack:
        node = stack.pop()
        yield node
        kind = type(node)
        if kind is ast.Name or kind is ast.Constant:
            continue
        target = functions if functions is not None and kind in _FUNCTIONS else stack
        for name in node._fields:
            value = getattr(node, name, None)
            if type(value) is list:
                target.extend(item for item in value if isinstance(item, ast.AST))
            elif isinstance(value, ast.AST) and not isinstance(value, ast.expr_context):
                target.append(value)


def is_special_name(name: str) -> bool:
    """Whether Python itself calls a method of this name, such as `__len__`."""
    return name.startswith("__") and name.endswith("__")


def _last(node: ast.expr) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    return target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")


@dataclass
class _FileReader:
    """What one file binds and reads."""

    functions: dict[str, str]  # as in _FileNames
    reads: list[ast.expr] = field(default_factory=list)
    calls: set[int] = field(default_factory=set)  # the reads that are called
    bound: set[str] = field(default_factory=set)
    outside: set[str] = field(default_factory=set)
    star: bool = False


class _PyNameUses:
    """Counts the uses of function names while the project's Python files are read."""

    def __init__(self, root_name: str, paths: Iterable[str]) -> None:
        #: The root's name and every folder and file name in the project. An import that starts with none of them is from
        #: outside; one that does may be the project's, also when a script puts its folder on `sys.path`.
        self._inside = {part.removesuffix(".py") for path in paths for part in path.split("/")} | {root_name}
        self._files: dict[str, _FileNames] = {}
        self.uses: Counter[str] = Counter()
        #: Calls whose target is not certain, and uses that are not calls.
        self.unmatched: Counter[str] = Counter()

    def add(self, path: str, tree: ast.Module) -> None:
        """Count every use of a name in one file."""
        found = _FileReader({node.name: node.name for node in tree.body if isinstance(node, _DEFINITIONS)})
        in_functions: list[ast.AST] = []
        for node in _nodes([tree], in_functions):
            self._read(node, found)
        # No function makes a call in module code, so no call link shows it.
        found.calls.clear()
        for node in _nodes(in_functions):
            self._read(node, found)
        bound = found.bound | found.functions.keys()
        names = _FileNames(
            found.functions, frozenset(found.outside - bound), frozenset(bound | found.outside) if found.star else None
        )
        self._files[path] = names
        for read in found.reads:
            if name := names.of(read):
                self.uses[name] += 1
                self.unmatched[name] += id(read) not in found.calls

    def _read(self, node: ast.AST, found: _FileReader) -> None:
        kind = type(node)
        if kind is ast.Name or kind is ast.Attribute:
            if type(node.ctx) is ast.Load:
                found.reads.append(node)
            elif kind is ast.Name:
                found.bound.add(node.id)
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
        elif any(_last(d) not in _PLAIN_DECORATORS for d in node.decorator_list):
            self._add_value(node.name)

    def add_text(self, text: str) -> None:
        """Count each word of a file that cannot be parsed once, so nothing in it looks unused."""
        for word in set(re.findall(r"[^\W\d]\w*", text)):
            self._add_value(word)

    def _add_value(self, name: str) -> None:
        self.uses[name] += 1
        self.unmatched[name] += 1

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
                names = found.bound if self._is_inside(alias.name) else found.outside
                names.add(alias.asname or alias.name.split(".")[0])
            return
        local = {alias.asname or alias.name: alias.name for alias in node.names if alias.name != "*"}
        if node.level or self._is_inside(node.module or ""):
            found.functions.update(local)
            found.star |= len(local) < len(node.names)
        else:
            found.outside |= local.keys()

    def _is_inside(self, module: str) -> bool:
        return module.split(".")[0] in self._inside

    def add_unmatched(self, path: str, func: ast.expr) -> None:
        """Count a call to *func* whose target is not certain."""
        names = self._files.get(path)
        if names and (name := names.of(func)):
            self.unmatched[name] += 1

    def rows(
        self, symbols: Iterable[SymbolEntry], call_edges: Iterable[CallEdge], test_files: set[str]
    ) -> list[NameUse]:
        """The names a reader needs: functions outside *test_files* that lack a caller or have unmatched calls.

        *symbols* are Python ones. A function with no caller and no row is one whose name nothing uses.
        """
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
