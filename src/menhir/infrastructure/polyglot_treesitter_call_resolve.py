"""Scoped call-edge resolution for the non-Rust polyglot languages.

Part of menhir.infrastructure.polyglot_treesitter; Rust call resolution lives in
`polyglot_treesitter_rust` and is dispatched by the facade.

A call edge exists only when the language's scoping rules name one definition: a name that is
explicitly bound and whose target does not hold that definition gets no edge, never a file or
method that merely shares the name.
"""
from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from menhir.infrastructure.polyglot_treesitter_bindings import FileImports, ImportTarget
from menhir.infrastructure.polyglot_treesitter_core import (
    _C_CPP_LANGS,
    _IMPLICIT_THIS_LANGS,
    _SELF_RECEIVERS,
    _TS_JS_LANGS,
    _child_text_by_field,
    _first_child_of_types,
    _node_text,
    _parse_tree,
)
from menhir.infrastructure.polyglot_treesitter_resolve import (
    _DECL_NODE_TYPES,
    PolyglotSymbolIndex,
    _decl_type,
    _type_name,
    _unique,
    build_symbol_index,
)
from menhir.infrastructure.polyglot_treesitter_symbols import (
    _extract_c_declarator_name,
    _extract_go_receiver_name,
    _extract_go_receiver_type,
)
from menhir.infrastructure.project_scanner_core import CallEdge

if TYPE_CHECKING:
    from tree_sitter import Node

_PARAM_NODE_TYPES = frozenset({
    "formal_parameter", "parameter_declaration", "parameter",  # Java/C++, Go/C++, Kotlin
    "required_parameter", "optional_parameter",  # TS/JS
})

_FUNCTION_NODE_TYPES = frozenset({
    "function_declaration", "generator_function_declaration", "method_definition",  # TS/JS
    "function_expression", "arrow_function", "function",  # TS/JS expressions
    "method_declaration", "constructor_declaration",  # Java, Go
    "secondary_constructor", "anonymous_function",  # Kotlin
    "function_definition", "func_literal",  # C/C++, Go closures
    "lambda_expression", "lambda_literal",  # Java/C++, Kotlin
    "function_item",  # Rust
})

_GO_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


@dataclass(frozen=True)
class _LocalScope:
    """One function's own names: its parameters (shadowing imports) and its declared types."""

    params: frozenset[str]
    types: dict[str, str]
    invokable_params: frozenset[str] = frozenset()


_NO_SCOPE = _LocalScope(frozenset(), {})
_NO_CLASS_TYPES: dict[str, str] = {}


def _go_type_name(text: str) -> str:
    """`*hybrid.Searcher` -> `hybrid.Searcher`: Go keeps the type's package qualifier."""
    raw = text.strip().lstrip("*&").strip()
    while raw.startswith("[]"):
        raw = raw[2:].strip()
    m = _GO_TYPE_NAME.match(raw)
    return m.group(0) if m else ""


def _named_type(node: Node, data: bytes, lang: str) -> tuple[str, str]:
    """`(declared name, type)` of one declaration node; the type keeps Go's package qualifier."""
    name, raw = _decl_type(node, data)
    if not name or not raw:
        return name, ""
    return name, (_go_type_name(raw) if lang == "go" else _type_name(raw))


def _kotlin_param_name(node: Node, data: bytes) -> str:
    ident = _first_child_of_types(node, ("simple_identifier",))
    return _node_text(ident, data).strip() if ident is not None else ""


def _kotlin_param_is_invokable(node: Node, data: bytes) -> bool:
    """A Kotlin parameter can be called when it is a function type or an untyped lambda param."""
    text = _node_text(node, data)
    return "->" in text or ":" not in text


def _is_kotlin_lambda_param(node: Node) -> bool:
    return (
        node.type == "variable_declaration"
        and node.parent is not None
        and node.parent.type == "lambda_parameters"
    )


def _record_type(found: dict[str, str], clashes: set[str], name: str, typ: str) -> None:
    if not name or not typ:
        return
    if found.get(name, typ) != typ:
        clashes.add(name)
    found[name] = typ


def _record_param(
    node: Node,
    data: bytes,
    lang: str,
    params: set[str],
    invokable: set[str],
    types: dict[str, str],
    clashes: set[str],
) -> None:
    name, typ = _named_type(node, data, lang)
    if lang == "kotlin" and not name:
        name = _kotlin_param_name(node, data)
    if name:
        params.add(name)
        if lang == "kotlin" and _kotlin_param_is_invokable(node, data):
            invokable.add(name)
    _record_type(types, clashes, name, typ)


def _function_scope(node: Node, data: bytes, lang: str) -> _LocalScope:
    """Parameters and declared types of one function body; nested functions are their own."""
    params: set[str] = set()
    invokable: set[str] = set()
    types: dict[str, str] = {}
    clashes: set[str] = set()
    stack = list(node.children)
    while stack:
        cur = stack.pop()
        if cur.type in _FUNCTION_NODE_TYPES:
            continue
        if cur.type in _PARAM_NODE_TYPES or (
            lang == "kotlin" and _is_kotlin_lambda_param(cur)
        ):
            _record_param(cur, data, lang, params, invokable, types, clashes)
        elif cur.type in _DECL_NODE_TYPES:
            name, typ = _named_type(cur, data, lang)
            _record_type(types, clashes, name, typ)
        stack.extend(cur.children)
    for name in clashes:
        types.pop(name, None)
    return _LocalScope(frozenset(params), types, frozenset(invokable))


def _ts_parameter_property(node: Node) -> bool:
    """A TS constructor parameter property (`private client: T`, `readonly client: T`)."""
    return node.type in ("required_parameter", "optional_parameter") and any(
        child.type in ("accessibility_modifier", "readonly") for child in node.children
    )


def _kotlin_field_parameter(node: Node) -> bool:
    """A Kotlin primary-constructor `val`/`var` parameter declares a property, not a name."""
    return node.type == "class_parameter" and any(
        child.type == "binding_pattern_kind" for child in node.children
    )


def _field_parameter_nodes(node: Node, data: bytes, lang: str) -> list[Node]:
    """The parameters of *node* that also declare a field of their own class declaration.

    A TS parameter property, a Kotlin primary-constructor `val`/`var` parameter and a Java
    record component all name a field; another constructor parameter names only its function.
    Their declared type is visible only inside the class or record declaring them.
    """
    if lang == "java" and node.type == "record_declaration":
        params = node.child_by_field_name("parameters")
        return [c for c in (params.children if params else ()) if c.type == "formal_parameter"]
    if lang == "kotlin":
        return [node] if _kotlin_field_parameter(node) else []
    if lang in _TS_JS_LANGS and node.type == "method_definition":
        if _child_text_by_field(node, "name", data) != "constructor":
            return []
        params = node.child_by_field_name("parameters")
        return [c for c in (params.children if params else ()) if _ts_parameter_property(c)]
    return []


def _is_class_node(node: Node, lang: str) -> bool:
    """Whether *node* opens a declaration whose field-parameters scope over its methods."""
    if lang in _TS_JS_LANGS:
        return node.type in ("class_declaration", "class")
    if lang == "kotlin":
        return node.type in ("class_declaration", "object_declaration")
    if lang == "java":
        return node.type in ("class_declaration", "record_declaration")
    return False


def _add_field_parameters(
    decls: Iterable[Node],
    data: bytes,
    lang: str,
    types: dict[str, str],
    clashes: set[str],
) -> None:
    for decl in decls:
        name, typ = _named_type(decl, data, lang)
        _record_type(types, clashes, name, typ)


def _class_field_types(node: Node, data: bytes, lang: str) -> dict[str, str]:
    """Field-parameter types a class/record declaration makes visible to its own methods.

    A nested class declaration's field-parameters answer to that declaration only, so the
    walk does not descend into one.
    """
    types: dict[str, str] = {}
    clashes: set[str] = set()
    _add_field_parameters(_field_parameter_nodes(node, data, lang), data, lang, types, clashes)
    stack = list(node.children)
    while stack:
        cur = stack.pop()
        if _is_class_node(cur, lang):
            continue
        _add_field_parameters(_field_parameter_nodes(cur, data, lang), data, lang, types, clashes)
        stack.extend(cur.children)
    for name in clashes:
        types.pop(name, None)
    return types


def _file_types(root: Node, data: bytes, lang: str) -> dict[str, str]:
    """Types of fields and top-level declarations: file-wide; parameters and locals are not.

    A field-parameter is scoped to its own class declaration (see `_class_field_types`) and
    never enters this file-wide map.
    """
    types: dict[str, str] = {}
    clashes: set[str] = set()
    stack = [root]
    while stack:
        cur = stack.pop()
        if cur.type in _FUNCTION_NODE_TYPES or cur.type in _PARAM_NODE_TYPES:
            continue
        if cur.type == "class_parameter":
            continue  # Kotlin: a constructor parameter is never a file-wide name
        if cur.type in _DECL_NODE_TYPES:
            name, typ = _named_type(cur, data, lang)
            _record_type(types, clashes, name, typ)
        stack.extend(cur.children)
    for name in clashes:
        types.pop(name, None)
    return types


class _CallResolver:
    """Resolves one call site in one file under the language's scoping rules."""

    def __init__(
        self,
        lang: str,
        rel_path: str,
        file_imports: FileImports,
        index: PolyglotSymbolIndex,
        imported: tuple[str, ...],
        file_types: dict[str, str],
    ) -> None:
        self.lang = lang
        self.rel_path = rel_path
        self.file_imports = file_imports
        self.index = index
        self.imported = imported
        self.file_types = file_types

    def resolve(
        self,
        callee: str,
        chain: list[str],
        class_ctx: str,
        recv_var: str,
        scope: _LocalScope,
        class_types: dict[str, str],
    ) -> str | None:
        if not chain:
            return self._bare(callee, class_ctx, scope)
        if len(chain) > 1:
            return self._member_chain(callee, chain, scope, class_types)
        return self._qualified(callee, chain[0], class_ctx, recv_var, scope, class_types)

    # --- bare calls --------------------------------------------------------------------------

    def _param_shadows_bare_call(self, callee: str, scope: _LocalScope) -> bool:
        """Whether a parameter makes a bare call unresolved.

        Java keeps methods and variables in separate namespaces; a Kotlin parameter only hides
        a callable name when it can be invoked itself (a function type or an untyped lambda
        parameter). Other languages keep the plain shadowing rule.
        """
        if self.lang == "java":
            return False
        if self.lang == "kotlin":
            return callee in scope.invokable_params
        return callee in scope.params

    def _bare(self, callee: str, class_ctx: str, scope: _LocalScope) -> str | None:
        if self._param_shadows_bare_call(callee, scope):
            return None  # a parameter shadows any import binding
        if class_ctx and self.lang in _IMPLICIT_THIS_LANGS:
            hit = self._own_method(callee, class_ctx)
            if hit:
                return hit
        # A bound name stops the search here, hit or not.
        targets = self.file_imports.targets((), callee)
        if targets:
            return self._exact(self._bare_symbol(target) for target in targets)
        hit = self.index.functions.get(self.rel_path, {}).get(callee)
        if hit:
            return hit
        decided, hit = self._package_function(callee)
        if decided:
            return hit
        return self._open_function(callee)

    def _bare_symbol(self, target: ImportTarget) -> str:
        """The exact definition a bound name names: a member of `owner`, else a function."""
        if target.owner:
            return self.index.methods.get(target.file, {}).get((target.owner, target.name), "")
        return self.index.functions.get(target.file, {}).get(target.name, "")

    def _open_function(self, callee: str) -> str | None:
        """A top-level function of exactly one open file; a `static` C function is not open."""
        paths: list[str] = []
        for file in self.file_imports.open_in(()):
            if file == self.rel_path or callee in self.index.static_functions.get(file, ()):
                continue
            sp = self.index.functions.get(file, {}).get(callee)
            if sp:
                paths.append(sp)
        return _unique(paths)

    def _package_function(self, callee: str) -> tuple[bool, str | None]:
        """`(decided, path)`: a function of the same declared package; several decide nothing."""
        key = self._package_key()
        if key is None:
            return False, None
        table = self.index.package_functions.get(key, {}).get(callee, {})
        paths = [
            sp for file, sp in table.items()
            if file != self.rel_path and self._package_file_visible(file)
        ]
        if not paths:
            return False, None
        return True, _unique(paths)

    def _package_key(self) -> tuple[str, ...] | None:
        package = self.file_imports.package
        if not package:
            return None
        if self.lang == "go":
            return ("go", os.path.dirname(self.rel_path), package)
        if self.lang == "kotlin":
            return ("kotlin", package)
        return None

    def _package_file_visible(self, file: str) -> bool:
        """Go `_test.go` files count only for a `_test.go` caller."""
        if self.lang != "go" or self.rel_path.endswith("_test.go"):
            return True
        return not file.endswith("_test.go")

    # --- qualified calls ---------------------------------------------------------------------

    def _qualified(
        self,
        callee: str,
        q: str,
        class_ctx: str,
        recv_var: str,
        scope: _LocalScope,
        class_types: dict[str, str],
    ) -> str | None:
        # 1. this/self/Go receiver variable: a method of the own class only.
        if q in _SELF_RECEIVERS or (recv_var and q == recv_var):
            return self._own_method(callee, class_ctx)
        # 2. A declared type: a local/parameter, else an enclosing class field-parameter,
        #    else a file-wide field; the method (T, f) on T's own definition.
        typ = scope.types.get(q) or class_types.get(q) or self.file_types.get(q)
        if typ:
            hit = self._method_of_type(typ, callee)
            if hit:
                return hit
        if q in scope.params:
            return None  # a parameter shadows the import binding, hit or not
        # 3. An imported name: module functions or an item's methods, hit or not.
        targets = self.file_imports.targets((), q)
        if targets:
            return self._exact(self._qualified_symbol(t, callee) for t in targets)
        # 4. The own class, else a type name in this file and the imported files.
        if q == class_ctx:
            return self._own_method(callee, class_ctx)
        return self._type_methods(q, callee)

    def _member_chain(
        self, callee: str, chain: list[str], scope: _LocalScope, class_types: dict[str, str]
    ) -> str | None:
        """A receiver of several segments never uses an import binding by its last segment."""
        last = chain[-1]
        typ = (
            scope.types.get(last) or class_types.get(last) or self.file_types.get(last) or last
        )
        return self._method_of_type(typ, callee)

    def _qualified_symbol(self, target: ImportTarget, callee: str) -> str:
        """The exact symbol `Q.f` names: a module's top-level function, else a method."""
        if not target.name:
            return self.index.functions.get(target.file, {}).get(callee, "")
        return self.index.methods.get(target.file, {}).get((target.name, callee), "")

    def _own_method(self, callee: str, class_ctx: str) -> str | None:
        if not class_ctx:
            return None
        return self.index.methods.get(self.rel_path, {}).get((class_ctx, callee))

    # --- types ---------------------------------------------------------------------------------

    def _method_of_type(self, typ: str, callee: str) -> str | None:
        """The method (T, f), resolved through T's own import binding when it has one.

        Go keeps the type's package qualifier (`hybrid.Searcher`) and resolves the package
        through that package's binding. Otherwise the method must exist exactly once in this
        file and the imported files.
        """
        qualifier = ""
        if self.lang == "go" and "." in typ:
            qualifier, typ = typ.rsplit(".", 1)
        targets = self.file_imports.targets((), qualifier or typ)
        if targets:
            return self._exact(self._typed_method(t, typ, callee) for t in targets)
        if qualifier:
            return None  # a Go package this file does not import from the repo
        return self._type_methods(typ, callee)

    def _typed_method(self, target: ImportTarget, typ: str, callee: str) -> str:
        """A method of the imported type: the target records the type's original name."""
        return self.index.methods.get(target.file, {}).get((target.name or typ, callee), "")

    def _type_methods(self, typ: str, callee: str) -> str | None:
        paths: list[str] = []
        for file in (self.rel_path, *self.imported):
            sp = self.index.methods.get(file, {}).get((typ, callee))
            if sp:
                paths.append(sp)
        return _unique(paths)

    @staticmethod
    def _exact(paths: Iterable[str]) -> str | None:
        """Across targets: one distinct path resolves, several or none do not."""
        distinct = list(dict.fromkeys(p for p in paths if p))
        return distinct[0] if len(distinct) == 1 else None


def _chain(text: str, sep: str) -> list[str]:
    return [part.strip() for part in text.split(sep) if part.strip()]


def _call_target(node: Node, data: bytes, lang: str) -> tuple[str, list[str]]:
    """`(callee name, receiver chain)`: the whole receiver chain is kept for non-Rust calls."""
    if lang == "java" and node.type == "method_invocation":
        name = _child_text_by_field(node, "name", data)
        return name, _chain(_child_text_by_field(node, "object", data), ".")
    fn_node = node.child_by_field_name("function")
    if fn_node is None and node.children:
        fn_node = node.children[0]
    if fn_node is None:
        return "", []
    raw = _node_text(fn_node, data).strip()
    for sep in ("::", "->", "."):
        if sep in raw:
            head, tail = raw.rsplit(sep, 1)
            return tail.strip(), _chain(head, sep)
    return raw, []


class _CallEdgeWalker:
    """Walks one parsed file and records a CallEdge for each call the rules resolve."""

    def __init__(
        self,
        lang: str,
        data: bytes,
        rel_path: str,
        tl_lookup: dict[tuple[str, str], str],
        method_lookup: dict[tuple[str, str, str], str],
        resolver: _CallResolver,
    ) -> None:
        self.lang = lang
        self.data = data
        self.rel_path = rel_path
        self.tl_lookup = tl_lookup
        self.method_lookup = method_lookup
        self.resolver = resolver
        self.edges: list[CallEdge] = []
        self._seen: set[tuple[str, str]] = set()

    def walk(
        self,
        node: Node,
        caller_sym: str = "",
        class_ctx: str = "",
        recv_var: str = "",
        scope: _LocalScope = _NO_SCOPE,
        class_types: dict[str, str] = _NO_CLASS_TYPES,
    ) -> None:
        class_ctx, recv_var = self._class_context(node, class_ctx, recv_var)
        if _is_class_node(node, self.lang):
            class_types = {**class_types, **_class_field_types(node, self.data, self.lang)}
        fn_name, class_ctx = self._function_context(node, class_ctx)
        if fn_name:
            caller_sym = self._caller_symbol(fn_name, class_ctx) or caller_sym
        if node.type in _FUNCTION_NODE_TYPES:
            scope = _function_scope(node, self.data, self.lang)
        if caller_sym and node.type in ("call_expression", "method_invocation"):
            self._record_call(node, caller_sym, class_ctx, recv_var, scope, class_types)
        for child in node.children:
            self.walk(child, caller_sym, class_ctx, recv_var, scope, class_types)

    def _class_context(
        self, node: Node, class_ctx: str, recv_var: str
    ) -> tuple[str, str]:
        nt, lang, data = node.type, self.lang, self.data
        if lang in _TS_JS_LANGS and nt in ("class_declaration", "class"):
            return _child_text_by_field(node, "name", data) or class_ctx, recv_var
        if lang == "kotlin" and nt in ("class_declaration", "object_declaration"):
            ident = _first_child_of_types(node, ("type_identifier", "simple_identifier"))
            name = _node_text(ident, data).strip() if ident is not None else class_ctx
            return name, recv_var
        if lang == "java" and nt in ("class_declaration", "record_declaration"):
            return _child_text_by_field(node, "name", data) or class_ctx, recv_var
        if lang in _C_CPP_LANGS and nt == "class_specifier":
            return _child_text_by_field(node, "name", data) or class_ctx, recv_var
        if lang == "go" and nt == "method_declaration":
            recv = node.child_by_field_name("receiver")
            if recv is not None:
                return (
                    _extract_go_receiver_type(recv, data),
                    _extract_go_receiver_name(recv, data),
                )
        return class_ctx, recv_var

    def _function_context(self, node: Node, class_ctx: str) -> tuple[str, str]:
        nt, lang, data = node.type, self.lang, self.data
        if lang in _TS_JS_LANGS and nt in (
            "function_declaration", "generator_function_declaration", "method_definition",
        ):
            return _child_text_by_field(node, "name", data), class_ctx
        if lang in _TS_JS_LANGS and nt == "variable_declarator" and not class_ctx:
            val = node.child_by_field_name("value")
            if val is not None and val.type in ("arrow_function", "function_expression", "function"):
                return _child_text_by_field(node, "name", data), class_ctx
        if lang == "kotlin" and nt == "function_declaration":
            ident = _first_child_of_types(node, ("simple_identifier",))
            name = _node_text(ident, data).strip() if ident is not None else ""
            return name, class_ctx
        if lang == "java" and nt == "method_declaration":
            return _child_text_by_field(node, "name", data), class_ctx
        if lang == "go" and nt in ("function_declaration", "method_declaration"):
            return _child_text_by_field(node, "name", data), class_ctx
        if lang in _C_CPP_LANGS and nt == "function_definition":
            decl = node.child_by_field_name("declarator")
            fn_name, qual_cls = _extract_c_declarator_name(decl, data)
            return fn_name, (qual_cls or class_ctx)
        return "", class_ctx

    def _caller_symbol(self, fn_name: str, class_ctx: str) -> str:
        if class_ctx and (self.rel_path, class_ctx, fn_name) in self.method_lookup:
            return self.method_lookup[(self.rel_path, class_ctx, fn_name)]
        return self.tl_lookup.get((self.rel_path, fn_name), "")

    def _record_call(
        self,
        node: Node,
        caller_sym: str,
        class_ctx: str,
        recv_var: str,
        scope: _LocalScope,
        class_types: dict[str, str],
    ) -> None:
        callee, chain = _call_target(node, self.data, self.lang)
        if not callee:
            return
        target = self.resolver.resolve(callee, chain, class_ctx, recv_var, scope, class_types)
        if target and target != caller_sym and (caller_sym, target) not in self._seen:
            self._seen.add((caller_sym, target))
            self.edges.append(CallEdge(caller_path=caller_sym, callee_path=target))


def extract_polyglot_call_edges(
    text: str,
    rel_path: str,
    lang: str,
    file_imports: FileImports | None,
    tl_lookup: dict[tuple[str, str], str],
    method_lookup: dict[tuple[str, str, str], str],
    imported_files: set[str] | None = None,
    symbol_index: PolyglotSymbolIndex | None = None,
) -> list[CallEdge]:
    """Extract intra-project CallEdges for one non-Rust file using Tree-sitter.

    A call gets an edge only when the language's scoping rules name one definition.
    """
    tree, data = _parse_tree(text, lang)
    if tree is None:
        return []
    index = symbol_index or build_symbol_index(tl_lookup, method_lookup)
    resolver = _CallResolver(
        lang,
        rel_path,
        file_imports or FileImports(),
        index,
        tuple(sorted(imported_files or ())),
        _file_types(tree.root_node, data, lang),
    )
    walker = _CallEdgeWalker(lang, data, rel_path, tl_lookup, method_lookup, resolver)
    walker.walk(tree.root_node)
    return walker.edges
