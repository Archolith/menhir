"""Rust-use resolution, symbol index, and call-edge extraction.

Part of menhir.infrastructure.polyglot_treesitter; re-exported by that facade.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Callable
from menhir.infrastructure.project_scanner import CallEdge
from menhir.infrastructure.polyglot_treesitter_core import (
    _TS_JS_LANGS, _C_CPP_LANGS, _SELF_RECEIVERS, _IMPLICIT_THIS_LANGS, _parse_tree, _node_text, _child_text_by_field, _first_child_of_types,
)
from menhir.infrastructure.polyglot_treesitter_js import JsModules, JsRef
from menhir.infrastructure.polyglot_treesitter_symbols import (
    _extract_c_declarator_name, _extract_go_receiver_name, _extract_go_receiver_type, _extract_rust_type_name,
)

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


def build_symbol_index(
    tl_lookup: dict[tuple[str, str], str],
    method_lookup: dict[tuple[str, str, str], str],
) -> PolyglotSymbolIndex:
    functions: dict[str, dict[str, str]] = {}
    methods: dict[str, dict[tuple[str, str], str]] = {}
    by_name: dict[str, dict[str, list[str]]] = {}
    for (fp, name), sp in tl_lookup.items():
        functions.setdefault(fp, {})[name] = sp
    for (fp, cls, name), sp in method_lookup.items():
        methods.setdefault(fp, {})[(cls, name)] = sp
        by_name.setdefault(fp, {}).setdefault(name, []).append(sp)
    return PolyglotSymbolIndex(functions, methods, by_name)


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


def _declared_types(root: Any, data: bytes, *, qualified: bool = False) -> dict[str, str]:
    """Map each name declared with a written type in this file to that type's simple name.

    File-wide, not scoped: a name declared with two different types is dropped, so an
    ambiguous receiver gets no edge rather than a guessed one.
    """
    found: dict[str, str] = {}
    clashes: set[str] = set()
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        if node.type not in _DECL_NODE_TYPES:
            continue
        type_node = node.child_by_field_name("type")
        name_node = (
            node.child_by_field_name("name")
            or node.child_by_field_name("pattern")
            or node.child_by_field_name("declarator")
        )
        if type_node is None or name_node is None:
            # Kotlin: `simple_identifier ':' user_type` children with no field names.
            ids = [c for c in node.children if c.type == "simple_identifier"]
            types = [c for c in node.children if c.type in ("user_type", "nullable_type")]
            if not ids or not types:
                continue
            name_node, type_node = ids[0], types[0]
        name = _decl_name(name_node, data)
        typ = _type_name(_node_text(type_node, data), qualified=qualified)
        if not name or not typ:
            continue
        if found.get(name, typ) != typ:
            clashes.add(name)
        found[name] = typ
    for name in clashes:
        found.pop(name, None)
    return found


def extract_polyglot_call_edges(
    text: str,
    rel_path: str,
    lang: str,
    file_import_names: dict[str, str],
    tl_lookup: dict[tuple[str, str], str],
    method_lookup: dict[tuple[str, str, str], str],
    js_modules: JsModules,
    imported_files: set[str] | None = None,
    symbol_index: PolyglotSymbolIndex | None = None,
) -> list[CallEdge]:
    """Extract intra-project CallEdges for one non-Python file using Tree-sitter.

    Resolution follows the Python scanner's rule: a call gets an edge only when its target is
    known, never by matching a method name. `obj.method()` on a receiver whose type is unknown
    (a field, a local, a parameter) gets no edge, so `buffer.getDouble()` is not attributed to
    the caller's own `getDouble`.
    """
    tree, data = _parse_tree(text, lang)
    if tree is None:
        return []

    index = symbol_index or build_symbol_index(tl_lookup, method_lookup)
    imported = tuple(sorted(imported_files or ()))
    declared = _declared_types(tree.root_node, data, qualified=lang in _TS_JS_LANGS)
    edges: list[CallEdge] = []
    seen: set[tuple[str, str]] = set()

    def add_edge(caller: str, callee: str) -> None:
        if caller and callee and caller != callee and (caller, callee) not in seen:
            seen.add((caller, callee))
            edges.append(CallEdge(caller_path=caller, callee_path=callee))

    def resolve_js_callee(callee_name: str, obj_name: str, class_ctx: str, plain: bool, at: int) -> str | None:
        """The same rule for TypeScript and JavaScript, where every name from another file is imported.

        *plain* is False when the receiver is itself a member (`a.b.run()`), so its name is not a variable.
        *at* is the byte where the call stands.
        """
        def method(owner: JsRef | None) -> str | None:
            return index.methods.get(owner.path, {}).get((owner.name, callee_name)) if owner else None

        def member_of_value(owner: JsRef | None) -> str | None:
            """An imported object, not a class: the one function of that name in the file that makes it."""
            if owner is None or any(cls == owner.name for cls, _ in index.methods.get(owner.path, {})):
                return None
            return _unique([
                *index.methods_by_name.get(owner.path, {}).get(callee_name, []),
                *filter(None, [index.functions.get(owner.path, {}).get(callee_name)]),
            ])

        def function(ref: JsRef | None) -> str | None:
            return index.functions.get(ref.path, {}).get(ref.name) if ref else None

        if obj_name in _SELF_RECEIVERS or (class_ctx and obj_name == class_ctx):
            return method(JsRef(rel_path, class_ctx))
        if not obj_name:
            return function(js_modules.named(rel_path, callee_name, at))
        if plain and js_modules.is_imported(rel_path, obj_name, at):
            ref = js_modules.imported(rel_path, obj_name, at)
            if ref is not None and ref.name == "*":  # import * as x; x.run()
                return function(js_modules.exported(ref.path, callee_name))
            return method(ref) or member_of_value(ref)
        return method(js_modules.named(rel_path, declared.get(obj_name, obj_name), at))

    def resolve_callee(
        callee_name: str, obj_name: str, class_ctx: str, recv_var: str = "", plain: bool = True, at: int = -1
    ) -> str | None:
        if lang in _TS_JS_LANGS:
            return resolve_js_callee(callee_name, obj_name, class_ctx, plain, at)
        is_self = obj_name in _SELF_RECEIVERS or (bool(recv_var) and obj_name == recv_var)
        # 1. Bare call of an explicitly imported symbol, such as a Java/Kotlin static import
        #    (`import static x.RepositoryUtils.toContainsLike`)
        if not obj_name and callee_name in file_import_names:
            tgt_file = file_import_names[callee_name]
            hit = index.functions.get(tgt_file, {}).get(callee_name)
            hit = hit or _unique(index.methods_by_name.get(tgt_file, {}).get(callee_name, []))
            if hit:
                return hit
        # 2. Call qualified by an imported module, package or class (`ledger.recordEntry`,
        #    `Foo.bar` after `import x.Foo`)
        if obj_name and not is_self and obj_name in file_import_names:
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
            hit = index.methods.get(rel_path, {}).get((class_ctx, callee_name))
            if hit:
                return hit
        if is_self:
            return None
        # 4. Receiver of known type: a type-qualified call (`Type::make()`, `Type.of()`), or a
        #    name declared in this file with a written type (`Ledger ledger`, `store: TokenStore`,
        #    `searcher *hybrid.Searcher`). The method must exist on that type in this file or an
        #    imported one, exactly once. An untyped receiver resolves to nothing.
        if obj_name:
            typ = declared.get(obj_name, obj_name)
            return _unique([
                sp
                for f in (rel_path, *imported)
                if (sp := index.methods.get(f, {}).get((typ, callee_name)))
            ])
        # 5. Bare call: same-file function, else a function defined in exactly one imported file
        hit = index.functions.get(rel_path, {}).get(callee_name)
        if hit:
            return hit
        return _unique([
            sp for f in imported if (sp := index.functions.get(f, {}).get(callee_name))
        ])

    def extract_call_target(call_node: Any) -> tuple[str, str, bool]:
        """Return (callee_name, qualifier_obj_name, whether the qualifier is one plain name)."""
        if lang == "java" and call_node.type == "method_invocation":
            name = _child_text_by_field(call_node, "name", data)
            obj = _child_text_by_field(call_node, "object", data)
            return name, obj, True
        fn_node = call_node.child_by_field_name("function")
        if fn_node is None and call_node.children:
            fn_node = call_node.children[0]
        if fn_node is None:
            return "", "", True
        raw = _node_text(fn_node, data).strip()
        if "::" in raw:
            parts = raw.rsplit("::", 1)
            return parts[1].strip(), parts[0].rsplit("::", 1)[-1].strip(), True
        if "->" in raw:
            parts = raw.rsplit("->", 1)
            return parts[1].strip(), parts[0].rsplit("->", 1)[-1].strip(), True
        if "." in raw:
            parts = raw.rsplit(".", 1)
            return parts[1].strip(), parts[0].rsplit(".", 1)[-1].strip(), "." not in parts[0]
        return raw, "", True

    def walk(node: Any, caller_sym: str = "", class_ctx: str = "", recv_var: str = "") -> None:
        nt = node.type
        next_caller = caller_sym
        next_class = class_ctx
        next_recv = recv_var

        # Enter class / impl scope
        if lang in _TS_JS_LANGS and nt in ("class_declaration", "class"):
            next_class = _child_text_by_field(node, "name", data) or class_ctx
        elif lang == "kotlin" and nt in ("class_declaration", "object_declaration"):
            ident = _first_child_of_types(node, ("type_identifier", "simple_identifier"))
            next_class = _node_text(ident, data).strip() if ident is not None else class_ctx
        elif lang == "java" and nt in ("class_declaration", "record_declaration"):
            next_class = _child_text_by_field(node, "name", data) or class_ctx
        elif lang == "rust" and nt == "impl_item":
            t_node = node.child_by_field_name("type")
            next_class = _extract_rust_type_name(t_node, data) if t_node is not None else class_ctx

        # Enter function / method scope
        fn_name = ""
        if lang in _TS_JS_LANGS and nt in ("function_declaration", "generator_function_declaration", "method_definition"):
            fn_name = _child_text_by_field(node, "name", data)
        elif lang in _TS_JS_LANGS and nt == "variable_declarator" and not class_ctx:
            val = node.child_by_field_name("value")
            if val is not None and val.type in ("arrow_function", "function_expression", "function"):
                fn_name = _child_text_by_field(node, "name", data)
        elif lang == "kotlin" and nt == "function_declaration":
            ident = _first_child_of_types(node, ("simple_identifier",))
            fn_name = _node_text(ident, data).strip() if ident is not None else ""
        elif lang == "java" and nt == "method_declaration":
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
            if next_class and (rel_path, next_class, fn_name) in method_lookup:
                next_caller = method_lookup[(rel_path, next_class, fn_name)]
            elif (rel_path, fn_name) in tl_lookup:
                next_caller = tl_lookup[(rel_path, fn_name)]

        # Record call sites inside a known caller
        if next_caller and nt in ("call_expression", "method_invocation"):
            callee_name, obj_name, plain = extract_call_target(node)
            if callee_name:
                target = resolve_callee(callee_name, obj_name, next_class, next_recv, plain, node.start_byte)
                if target:
                    add_edge(next_caller, target)

        for ch in node.children:
            walk(ch, caller_sym=next_caller, class_ctx=next_class, recv_var=next_recv)

    walk(tree.root_node)
    return edges
