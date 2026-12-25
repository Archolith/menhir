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
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

from menhir.domain.utils import symbol_structure_path
from menhir.infrastructure.project_scanner_core import CallEdge, NameUse, SymbolEntry

#: Decorators that change how a function is called, not who calls it. Any other may register it.
_PLAIN_DECORATORS = frozenset({
    "property", "cached_property", "setter", "getter", "deleter", "staticmethod", "classmethod", "abstractmethod",
    "override", "overload", "contextmanager", "asynccontextmanager", "wraps", "cache", "lru_cache",
})
_BUILTINS = frozenset(dir(builtins))
_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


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


def _nodes(tree: ast.Module) -> Iterator[ast.AST]:
    """Every node under *tree*, in no particular order. `ast.walk` takes about twice as long."""
    stack: list[ast.AST] = [tree]
    while stack:
        node = stack.pop()
        yield node
        for name in node._fields:
            value = getattr(node, name, None)
            if type(value) is list:
                stack.extend(item for item in value if isinstance(item, ast.AST))
            elif isinstance(value, ast.AST) and not isinstance(value, (ast.expr_context, ast.Constant)):
                stack.append(value)


def _bound_name(node: ast.AST) -> str:
    """The name a definition, a parameter or an assignment gives a value, or ""."""
    if isinstance(node, _DEFINITIONS):
        return node.name
    if isinstance(node, ast.arg):
        return node.arg
    return node.id if isinstance(node, ast.Name) else ""


def _last(node: ast.expr) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    return target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")


class _PyNameUses:
    """Counts the uses of function names while the project's Python files are read."""

    def __init__(self, paths: Iterable[str]) -> None:
        #: Every folder and file name in the project. An import that starts with none of them is from
        #: outside; one that does may be the project's, also when a script puts its folder on `sys.path`.
        self._inside = {part.removesuffix(".py") for path in paths for part in path.split("/")}
        self._files: dict[str, _FileNames] = {}
        self.uses: Counter[str] = Counter()
        self.unmatched: Counter[str] = Counter()

    def add(self, path: str, tree: ast.Module) -> None:
        """Count every use of a name in one file."""
        reads: list[ast.expr] = []
        bound: set[str] = set()
        functions = {node.name: node.name for node in tree.body if isinstance(node, _DEFINITIONS)}
        outside: set[str] = set()
        star = False
        for node in _nodes(tree):
            if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
                reads.append(node)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                star |= self._add_import(node, functions, bound, outside)
            elif isinstance(node, ast.Call):
                # `getattr(x, "name")` is a use that shows no name.
                if _last(node) == "getattr" and len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                    self.uses[str(node.args[1].value)] += 1
            elif name := _bound_name(node):
                bound.add(name)
                if any(_last(d) not in _PLAIN_DECORATORS for d in getattr(node, "decorator_list", ())):
                    self.uses[name] += 1
        bound |= functions.keys()
        names = _FileNames(functions, frozenset(outside - bound), frozenset(bound | outside) if star else None)
        self._files[path] = names
        self.uses.update(name for name in map(names.of, reads) if name)

    def _add_import(
        self, node: ast.Import | ast.ImportFrom, functions: dict[str, str], bound: set[str], outside: set[str]
    ) -> bool:
        """Sort what one statement imports; True for a star import from the project."""
        if isinstance(node, ast.Import):
            for alias in node.names:
                names = bound if self._is_inside(alias.name) else outside
                names.add(alias.asname or alias.name.split(".")[0])
            return False
        locals_ = {alias.asname or alias.name: alias.name for alias in node.names if alias.name != "*"}
        if node.level or self._is_inside(node.module or ""):
            functions.update(locals_)
            return len(locals_) < len(node.names)
        outside |= locals_.keys()
        return False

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
            if symbol.kind == "class" or name.startswith("__") or symbol.file_path in test_files:
                continue
            path = symbol_structure_path(symbol.file_path, name, symbol.parent)
            if self.uses[name] > 0 and (self.unmatched[name] or path not in called):
                names.add(name)
        return [NameUse(name, self.uses[name], self.unmatched[name]) for name in sorted(names)]
