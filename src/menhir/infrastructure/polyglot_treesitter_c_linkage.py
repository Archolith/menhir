"""Which definition a C call reaches in another file.

Part of menhir.infrastructure.polyglot_treesitter; internal to the call resolver.

C has one definition of a function that is not `static` in a program, whichever file holds it, and a
caller names it by a prototype that its own file or a header brings in. Headers include headers, so
what a file sees is everything its `#include` lines reach. Only C: C++ adds overloads and namespaces.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from menhir.infrastructure.polyglot_treesitter_bindings import FileImports
from menhir.infrastructure.polyglot_treesitter_core import (
    _C_CPP_LANGS,
    _node_text,
    lang_for_path,
)
from menhir.infrastructure.polyglot_treesitter_symbols import _extract_c_declarator_name
from menhir.infrastructure.project_scanner_classification import _classify_file_role

if TYPE_CHECKING:
    from tree_sitter import Node

_FUNCTION_WRAPPERS = frozenset({"pointer_declarator", "attributed_declarator"})
_FILE_LEVEL = frozenset({"translation_unit", "linkage_specification", "declaration_list", "ERROR"})


def record_c_functions(root: Node, data: bytes, bound: FileImports) -> None:
    """Note the functions a C file defines at its top level, and those it only declares."""
    own: set[str] = set()  # a `static` prototype makes the definition `static` too
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "function_definition":
            name, owner = _extract_c_declarator_name(node.child_by_field_name("declarator"), data)
            if name and not owner:
                bound.c_functions[name] = _is_static(node, data) and bound.c_functions.get(name, True)
        elif node.type == "declaration":
            names = own if _is_static(node, data) else bound.c_prototypes
            for declarator in node.children_by_field_name("declarator"):
                names.update(_declared_function(declarator, data))
        elif node.type == "function_declarator":  # in a line the parser gave up on, over a macro
            bound.c_prototypes.update(_declared_function(node, data))
        elif node.type in _FILE_LEVEL or node.type.startswith("preproc_"):
            stack.extend(node.named_children)
    bound.c_functions.update(dict.fromkeys(own & bound.c_functions.keys(), True))


def _declared_function(declarator: Node, data: bytes) -> list[str]:
    """The function a declarator names: `int *f(void)` does, `int (*f)(void)` is a pointer to one."""
    node: Node | None = declarator
    while node is not None and node.type in _FUNCTION_WRAPPERS:
        node = node.child_by_field_name("declarator")
    if node is None or node.type != "function_declarator":
        return []
    name = _prototype_name(node)
    return [_node_text(name, data)] if name is not None else []


def _prototype_name(function: Node) -> Node | None:
    """The name in `f(int)`, `(f)(int)` and `API int (f)(int)`; None for a pointer to a function.

    With a macro in front, the parser takes the last for a function `int` whose parameter is `f`.
    """
    inner = function.child_by_field_name("declarator")
    if inner is None or inner.type == "identifier":
        return inner
    if inner.type == "function_declarator":
        inner = inner.child_by_field_name("parameters")
    while inner is not None and inner.named_child_count == 1:
        inner = inner.named_children[0]
        if inner.type in ("identifier", "type_identifier"):
            return inner
        if inner.type != "parameter_declaration":
            return None
    return None


def _is_static(node: Node, data: bytes) -> bool:
    return any(
        child.type == "storage_class_specifier" and _node_text(child, data).strip() == "static"
        for child in node.children
    )


@dataclass(frozen=True)
class CLinkage:
    """Function name -> files, for every scanned C file; built once per scan."""

    declared: dict[str, list[str]] = field(default_factory=dict)  # by a prototype that is not `static`
    defined: dict[str, list[str]] = field(default_factory=dict)
    external: dict[str, list[str]] = field(default_factory=dict)  # defined in a `.c` file, not `static`
    includes: dict[str, set[str]] = field(default_factory=dict)  # file -> files it includes itself

    @classmethod
    def build(cls, file_imports: Mapping[str, FileImports]) -> CLinkage:
        linkage = cls()
        for file, bound in file_imports.items():
            if lang_for_path(file) not in _C_CPP_LANGS:
                continue
            linkage.includes[file] = bound.direct_files.get((), set())
            for name in bound.c_prototypes:
                linkage.declared.setdefault(name, []).append(file)
            for name, static in bound.c_functions.items():
                linkage.defined.setdefault(name, []).append(file)
                if not static and not file.lower().endswith(".h"):
                    linkage.external.setdefault(name, []).append(file)
        return linkage

    def included_by(self, file: str) -> set[str]:
        """Every scanned file the `#include` lines of *file* reach, without itself."""
        seen = {file}
        stack = [file]
        while stack:
            new = self.includes.get(stack.pop(), set()) - seen
            seen |= new
            stack.extend(new)
        seen.discard(file)
        return seen

    def file_of(self, name: str, caller: str, included: set[str]) -> tuple[bool, str]:
        """`(decided, file)`: the file whose definition of *name* a call in *caller* reaches.

        Two candidates leave the call without a link, because a build option or the program being
        built picks one. A header that declares a function and also defines a stand-in for builds
        without it means the real one, and a test's replacement serves only tests. Not decided:
        nothing that *caller* sees names it.
        """
        declaring = [f for f in self.declared.get(name, ()) if f == caller or f in included]
        if declaring:
            candidates = [f for f in self.external.get(name, ()) if f != caller]
            if len(candidates) > 1 and _classify_file_role(caller) != "test":
                candidates = [f for f in candidates if _classify_file_role(f) != "test"] or candidates
            if len(candidates) > 1:
                beside = {os.path.splitext(f)[0] + ".c" for f in declaring}
                candidates = [f for f in candidates if f in beside] or candidates
            if candidates:
                return True, candidates[0] if len(candidates) == 1 else ""
        defining = [f for f in self.defined.get(name, ()) if f in included]
        if defining:
            return True, defining[0] if len(defining) == 1 else ""
        return False, ""
