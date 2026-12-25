"""Rust-use resolution, symbol index, and call-edge extraction.

Part of menhir.infrastructure.polyglot_treesitter; re-exported by that facade.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable
from menhir.infrastructure.project_scanner import CallEdge
from menhir.infrastructure.polyglot_treesitter_core import (
    _TS_JS_LANGS, _C_CPP_LANGS, _SELF_RECEIVERS, _IMPLICIT_THIS_LANGS, _parse_tree, _node_text, _child_text_by_field, _first_child_of_types,
)
from menhir.infrastructure.polyglot_treesitter_js import JsModules
from menhir.infrastructure.polyglot_treesitter_js_calls import JsCalls
from menhir.infrastructure.polyglot_treesitter_symbols import (
    _extract_c_declarator_name, _extract_go_receiver_name, _extract_go_receiver_type, _extract_rust_type_name,
)

if TYPE_CHECKING:
    from tree_sitter import Node

def _resolve_rust_use(
    importer: str,
    use_expr: str,
    file_set: set[str],
    add_edge: Callable[[str, str, list[str] | None], None],
) -> None:
    # Expand simple brace groups `crate::foo::{a, b}`
    m = re.match(r"^([A-Za-z0-9_:]+)::\{([^}]+)\}$", use_expr)
    if m:
        prefix, inner = m.group(1), m.group(2)
        items = [x.strip() for x in inner.split(",") if x.strip()]
    else:
        prefix, items = use_expr, []

    parts = [p for p in prefix.split("::") if p]
    if not parts:
        return
    if parts[0] == "crate":
        base_parts = ["src"]
        rest = parts[1:]
    elif parts[0] == "self":
        d = os.path.dirname(importer)
        base_parts = d.split("/") if d else ["src"]
        rest = parts[1:]
    elif parts[0] == "super":
        d = os.path.dirname(os.path.dirname(importer))
        base_parts = d.split("/") if d else ["src"]
        rest = parts[1:]
    else:
        return

    # Try longest module prefix matching a file (`src/a/b.rs` or `src/a/b/mod.rs`)
    for cut in range(len(rest), 0, -1):
        mod_rel = "/".join(base_parts + rest[:cut])
        for cand in (f"{mod_rel}.rs", f"{mod_rel}/mod.rs"):
            if cand in file_set and cand != importer:
                local_names = items if items else ([rest[-1]] if cut < len(rest) else [])
                add_edge(importer, cand, local_names)
                return


@dataclass(frozen=True)
class PolyglotSymbolIndex:
    """`tl_lookup` / `method_lookup` regrouped by file, built once per scan.

    Resolving against the flat lookups meant scanning every symbol in the project for each
    imported file of each source file; on a 936-file Kotlin repo that was the largest single cost.
    """

    functions: dict[str, dict[str, str]]  # file -> name -> symbol path
    methods: dict[str, dict[tuple[str, str], str]]  # file -> (class, name) -> symbol path
    methods_by_name: dict[str, dict[str, list[str]]]  # file -> name -> symbol paths
    classes: dict[str, dict[str, str]]  # file -> name -> symbol path
    packages: dict[str, str]  # Go, Java or Kotlin file -> its package
    package_functions: dict[str, dict[str, list[str]]]  # package -> name -> symbol paths
    package_methods: dict[str, dict[tuple[str, str], list[str]]]
    package_classes: dict[str, dict[str, list[str]]]


def build_symbol_index(
    tl_lookup: dict[tuple[str, str], str],
    method_lookup: dict[tuple[str, str, str], str],
    class_lookup: dict[tuple[str, str], str],
    packages: dict[str, str],
) -> PolyglotSymbolIndex:
    functions: dict[str, dict[str, str]] = {}
    methods: dict[str, dict[tuple[str, str], str]] = {}
    by_name: dict[str, dict[str, list[str]]] = {}
    for (fp, name), sp in tl_lookup.items():
        functions.setdefault(fp, {})[name] = sp
    for (fp, cls, name), sp in method_lookup.items():
        methods.setdefault(fp, {})[(cls, name)] = sp
        by_name.setdefault(fp, {}).setdefault(name, []).append(sp)
    classes: dict[str, dict[str, str]] = {}
    for (fp, name), sp in class_lookup.items():
        classes.setdefault(fp, {})[name] = sp
    return PolyglotSymbolIndex(
        functions, methods, by_name, classes, packages,
        _by_package(functions, packages), _by_package(methods, packages), _by_package(classes, packages),
    )


def _by_package[K](table: dict[str, dict[K, str]], packages: dict[str, str]) -> dict[str, dict[K, list[str]]]:
    found: dict[str, dict[K, list[str]]] = {}
    for path, package in packages.items():
        for key, symbol in table.get(path, {}).items():
            found.setdefault(package, {}).setdefault(key, []).append(symbol)
    return found


def _unique(paths: list[str]) -> str | None:
    return paths[0] if paths and len(set(paths)) == 1 else None


_DECL_NODE_TYPES = frozenset({
    "field_declaration", "formal_parameter", "local_variable_declaration",  # Java, C++, Go, Rust
    "parameter_declaration", "var_spec", "declaration",  # Go, C/C++
    "public_field_definition", "required_parameter", "optional_parameter",  # TS
    "variable_declarator", "let_declaration", "parameter",  # TS, Rust
    "class_parameter", "variable_declaration",  # Kotlin (no field names; see below)
})


_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:(?:\.|::)[A-Za-z_][A-Za-z0-9_]*)*")


_FUNCTION_NODE_TYPES = frozenset({
    "function_declaration", "method_declaration", "constructor_declaration", "compact_constructor_declaration",
    "function_item", "function_definition",
})


_GO_DECLARATIONS = frozenset({"field_declaration", "parameter_declaration", "var_spec"})


_JAVA_TYPES = ("class_declaration", "record_declaration", "interface_declaration", "enum_declaration")


_TYPE_QUALIFIERS = frozenset({"const", "mut", "dyn", "impl", "struct", "class", "volatile"})


def _type_name(text: str, *, qualified: bool = False) -> str:
    """`*hybrid.Searcher` -> `Searcher`, or all of it when *qualified*. `&mut Foo` -> `Foo`."""
    for m in _TYPE_NAME.finditer(text):
        if m.group(0) not in _TYPE_QUALIFIERS:
            return m.group(0) if qualified else re.split(r"\.|::", m.group(0))[-1]
    return ""


def _decl_name(node: Any, data: bytes) -> str:
    """The bound identifier, looking through declarators (`*p`, `&r`, `x = ...`) but never
    into a function declarator, which declares a function rather than a typed name."""
    if node.type.endswith("identifier"):
        return _node_text(node, data).strip()
    if "declarator" not in node.type or node.type == "function_declarator":
        return ""
    for ch in node.children:
        name = _decl_name(ch, data)
        if name:
            return name
    return ""


def _declared_types(root: Node, data: bytes, *, inside: bool, skip: frozenset[str] = frozenset()) -> dict[str, str]:
    """Map each name declared under *root* to the name of its written type.

    A name with no written type, or with two, maps to "": it hides one of the same name further out, and a
    call on it gets no edge rather than a guessed one. *inside* says whether to look into functions.
    """
    found: dict[str, str] = {}
    stack = [root]
    while stack:
        node = stack.pop()
        if inside or node.type not in _FUNCTION_NODE_TYPES:
            stack.extend(node.children)
        for name, typ in _declarations(node, data) if node.type not in skip else ():
            found[name] = typ if found.get(name, typ) == typ else ""
    return found


def _declarations(node: Node, data: bytes) -> list[tuple[str, str]]:
    """(name, written type or "") of each name that *node* declares."""
    if node.type in ("short_var_declaration", "range_clause"):
        return _go_declarations(node, data)
    if node.type not in _DECL_NODE_TYPES:
        return []
    type_node = node.child_by_field_name("type")
    names = node.children_by_field_name("name") or [
        n for f in ("pattern", "declarator") if (n := node.child_by_field_name(f)) is not None
    ]
    if not names:  # Kotlin: `simple_identifier ':' user_type` children with no field names
        names = [c for c in node.children if c.type == "simple_identifier"][:1]
        type_node = _first_child_of_types(node, ("user_type", "nullable_type"))
    if type_node is None and node.type == "variable_declarator":
        return []  # Java: the declaration around it has the type
    # Go names a type of another package `http.Handler`, which is not a `Handler` of this one.
    qualified = node.type in _GO_DECLARATIONS
    typ = _type_name(_node_text(type_node, data), qualified=qualified) if type_node is not None else ""
    return [(name, typ) for n in names if (name := _decl_name(n, data))]


def _go_declarations(node: Node, data: bytes) -> list[tuple[str, str]]:
    """`x := Store{}` and `x := &Store{}` say what x is. Any other `:=` only says that x is a new name."""
    left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
    names = [_node_text(c, data) for c in left.children if c.is_named] if left is not None else []
    values = [c for c in right.children if c.is_named] if right is not None and right.type == "expression_list" else []
    types = []
    for value in values if len(values) == len(names) else ():
        made = value.child_by_field_name("operand") if value.type == "unary_expression" else value
        is_new = made is not None and made.type == "composite_literal"
        types.append(_type_name(_child_text_by_field(made, "type", data), qualified=True) if is_new else "")
    types += [""] * (len(names) - len(types))
    return [(name, typ) for name, typ in zip(names, types, strict=True) if name != "_"]


def extract_polyglot_call_edges(
    text: str,
    rel_path: str,
    lang: str,
    file_import_names: dict[str, str],
    index: PolyglotSymbolIndex,
    js_modules: JsModules,
    imported_files: set[str] | None = None,
) -> list[CallEdge]:
    """Extract intra-project CallEdges for one non-Python file using Tree-sitter.

    Resolution follows the Python scanner's rule: a call gets an edge only when its target is
    known, never by matching a method name. `obj.method()` on a receiver whose type is unknown
    (a field, a local, a parameter) gets no edge, so `buffer.getDouble()` is not attributed to
    the caller's own `getDouble`. Making an object calls its class.
    """
    tree, data = _parse_tree(text, lang)
    if tree is None:
        return []

    edges: list[CallEdge] = []
    seen: set[tuple[str, str]] = set()

    def add_edge(caller: str, callee: str) -> None:
        if caller and callee and caller != callee and (caller, callee) not in seen:
            seen.add((caller, callee))
            edges.append(CallEdge(caller_path=caller, callee_path=callee))

    if lang in _TS_JS_LANGS:
        for edge in JsCalls(rel_path, tree.root_node, data, js_modules, index).edges():
            add_edge(*edge)
        return edges

    imported = tuple(sorted(imported_files or ()))
    package = index.packages.get(rel_path, "")
    functions = index.functions.get(rel_path, {})
    methods = index.methods.get(rel_path, {})
    #: What fields and the file's own variables hold. In Go a field is only reached through its struct.
    fields = _declared_types(tree.root_node, data, inside=False)
    outer = _declared_types(
        tree.root_node, data, inside=False, skip=frozenset({"field_declaration"} if lang == "go" else ())
    )

    def nearest[K](
        table: dict[str, dict[K, str]], in_package: dict[str, dict[K, list[str]]], key: K
    ) -> str | None:
        """*key* in this file, else in its package, else in exactly one imported file. Go has no such import."""
        hit = table.get(rel_path, {}).get(key) or _unique(in_package.get(package, {}).get(key, []))
        if hit or lang == "go":
            return hit
        return _unique([sp for f in imported if (sp := table.get(f, {}).get(key))])

    def in_go_package(name: str) -> str:
        """The project package that *name* was imported as, or "" for one from elsewhere."""
        return index.packages.get(file_import_names.get(name, ""), "")

    def method_of(typ: str, name: str) -> str | None:
        qualifier, _, simple = typ.rpartition(".")
        if qualifier:
            return _unique(index.package_methods.get(in_go_package(qualifier), {}).get((simple, name), []))
        return nearest(index.methods, index.package_methods, (typ, name))

    def resolve_class(name: str) -> str | None:
        """The class that `new name()` makes."""
        if name not in functions and name in file_import_names:
            return index.classes.get(file_import_names[name], {}).get(name)
        return nearest(index.classes, index.package_classes, name)

    def resolve_callee(
        callee_name: str, receiver: str, class_ctx: str, recv_var: str, types: dict[str, str]
    ) -> str | None:
        obj_name = re.split(r"\.|::|->", receiver)[-1].strip()
        plain = obj_name == receiver
        is_self = obj_name in _SELF_RECEIVERS or (bool(recv_var) and receiver == recv_var)
        # A parameter or variable that holds a function hides the function of that name, except in Java
        if not obj_name and lang != "java" and callee_name in types and callee_name not in outer:
            return None
        # 1. Bare call of an explicitly imported symbol, such as a Java/Kotlin static import
        #    (`import static x.RepositoryUtils.toContainsLike`)
        if not obj_name and callee_name in file_import_names and lang != "go":
            tgt_file = file_import_names[callee_name]
            hit = index.functions.get(tgt_file, {}).get(callee_name)
            hit = hit or _unique(index.methods_by_name.get(tgt_file, {}).get(callee_name, []))
            if hit:
                return hit
        # 2. Call qualified by an imported module, package or class (`ledger.recordEntry`,
        #    `Foo.bar` after `import x.Foo`), unless a local name hides it
        if obj_name and not is_self and obj_name in file_import_names and not (plain and obj_name in types):
            if lang == "go":
                return _unique(index.package_functions.get(in_go_package(obj_name), {}).get(callee_name, []))
            tgt_file = file_import_names[obj_name]
            hit = index.functions.get(tgt_file, {}).get(callee_name)
            hit = hit or index.methods.get(tgt_file, {}).get((obj_name, callee_name))
            return hit or _unique(index.methods_by_name.get(tgt_file, {}).get(callee_name, []))
        # 3. The caller's own class: `this.foo()`, `self.foo()`, Go `s.foo()` on the receiver,
        #    `Own.foo()`, or a bare `foo()` where the language allows an implicit `this`
        if class_ctx and (
            is_self
            or obj_name == class_ctx
            or (not obj_name and lang in _IMPLICIT_THIS_LANGS)
        ):
            hit = method_of(class_ctx, callee_name)
            if hit:
                return hit
        if is_self:
            return None
        # 4. Receiver of known type: a type-qualified call (`Type::make()`, `Type.of()`), or a name
        #    declared with a written type in this function, or a field (`Ledger ledger`,
        #    `searcher *hybrid.Searcher`). The method must exist on that type, exactly once. An untyped
        #    receiver resolves to nothing.
        if obj_name:
            return method_of((types if plain else fields).get(obj_name, obj_name), callee_name)
        # 5. Bare call: a function of this file or package, or of exactly one imported file
        return nearest(index.functions, index.package_functions, callee_name)

    def extract_call_target(call_node: Any) -> tuple[str, str]:
        """Return (callee_name, the receiver as written) from a call AST node."""
        if lang == "java" and call_node.type == "method_invocation":
            name = _child_text_by_field(call_node, "name", data)
            obj = _child_text_by_field(call_node, "object", data)
            return name, obj
        fn_node = call_node.child_by_field_name("function")
        if fn_node is None and call_node.children:
            fn_node = call_node.children[0]
        if fn_node is None:
            return "", ""
        raw = _node_text(fn_node, data).strip()
        if "::" in raw:
            parts = raw.rsplit("::", 1)
            return parts[1].strip(), parts[0].strip()
        if "->" in raw:
            parts = raw.rsplit("->", 1)
            return parts[1].strip(), parts[0].strip()
        if "." in raw:
            parts = raw.rsplit(".", 1)
            return parts[1].strip(), parts[0].strip()
        return raw, ""

    def walk(node: Any, types: dict[str, str], caller_sym: str = "", class_ctx: str = "", recv_var: str = "") -> None:
        nt = node.type
        next_caller = caller_sym
        next_class = class_ctx
        next_recv = recv_var

        # Enter class / impl scope
        if lang == "kotlin" and nt in ("class_declaration", "object_declaration"):
            ident = _first_child_of_types(node, ("type_identifier", "simple_identifier"))
            next_class = _node_text(ident, data).strip() if ident is not None else class_ctx
        elif lang == "java" and nt in _JAVA_TYPES:
            next_class = _child_text_by_field(node, "name", data) or class_ctx
        elif lang == "rust" and nt == "impl_item":
            t_node = node.child_by_field_name("type")
            next_class = _extract_rust_type_name(t_node, data) if t_node is not None else class_ctx
        elif lang == "rust" and nt == "trait_item":
            next_class = _child_text_by_field(node, "name", data)

        # Enter function / method scope
        fn_name = ""
        if lang == "kotlin" and nt == "function_declaration":
            ident = _first_child_of_types(node, ("simple_identifier",))
            fn_name = _node_text(ident, data).strip() if ident is not None else ""
        elif lang == "java" and nt in (
            "method_declaration", "constructor_declaration", "compact_constructor_declaration",
        ):
            fn_name = _child_text_by_field(node, "name", data)
        elif lang == "go" and nt in ("function_declaration", "method_declaration"):
            fn_name = _child_text_by_field(node, "name", data)
            if nt == "method_declaration":
                recv = node.child_by_field_name("receiver")
                next_class = _extract_go_receiver_type(recv, data) if recv is not None else ""
                next_recv = _extract_go_receiver_name(recv, data) if recv is not None else ""
        elif lang == "rust" and nt == "function_item":
            fn_name = _child_text_by_field(node, "name", data)
        elif lang in _C_CPP_LANGS and nt == "class_specifier":
            next_class = _child_text_by_field(node, "name", data) or class_ctx
        elif lang in _C_CPP_LANGS and nt == "function_definition":
            decl = node.child_by_field_name("declarator")
            fn_name, qual_cls = _extract_c_declarator_name(decl, data)
            if qual_cls:
                next_class = qual_cls

        if fn_name:
            types = outer | _declared_types(node, data, inside=True)
            next_caller = methods.get((next_class, fn_name)) or functions.get(fn_name) or next_caller

        # Record call sites inside a known caller
        if next_caller and nt in ("call_expression", "method_invocation"):
            callee_name, receiver = extract_call_target(node)
            if callee_name:
                target = resolve_callee(callee_name, receiver, next_class, next_recv, types)
                if target is None and lang == "kotlin" and not receiver:  # Kotlin has no `new`
                    target = resolve_class(callee_name)
                if target:
                    add_edge(next_caller, target)
        elif next_caller and nt in ("object_creation_expression", "new_expression"):
            # `new Listener() { ... }` makes a class of its own, and Listener may be an interface.
            if _first_child_of_types(node, ("class_body",)) is None:
                add_edge(next_caller, resolve_class(_type_name(_child_text_by_field(node, "type", data))) or "")

        for ch in node.children:
            walk(ch, types, caller_sym=next_caller, class_ctx=next_class, recv_var=next_recv)

    walk(tree.root_node, outer)
    return edges
