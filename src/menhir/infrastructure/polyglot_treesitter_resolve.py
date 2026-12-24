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
    _TS_JS_LANGS, _JVM_LANGS, _C_CPP_LANGS, _SELF_RECEIVERS, _IMPLICIT_THIS_LANGS, _parse_tree, _node_text, _child_text_by_field, _first_child_of_types,
)
from menhir.infrastructure.polyglot_treesitter_symbols import (
    _extract_c_declarator_name, _extract_go_receiver_name, _extract_go_receiver_type, _extract_rust_type_name,
)

_CRATE_ROOT_FILES = frozenset({"mod.rs", "lib.rs", "main.rs", "build.rs"})
_CRATE_ROOT_DIRS = frozenset({"tests", "examples", "benches", "bin"})


def _strip_rust_comments(text: str) -> str:
    """Drop `//` and `/* */` comments so a use tree can be read as plain text."""
    out: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("//", i):
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
        elif text.startswith("/*", i):
            i += 2
            depth = 1
            while i < len(text) and depth:
                if text.startswith("/*", i):
                    depth += 1
                    i += 2
                elif text.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            out.append(" ")
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def _split_rust_use_items(text: str) -> list[str]:
    """Split a group's body on its top-level commas; nested groups stay whole."""
    items: list[str] = []
    depth = 0
    cur: list[str] = []
    for ch in text:
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
        if ch == "," and depth == 0:
            items.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    items.append("".join(cur))
    return [item for item in (i.strip() for i in items) if item]


def _rust_use_leaves(use_expr: str) -> list[tuple[list[str], str | None]]:
    """One `(path parts, local name)` per leaf of a `use` declaration (#1524).

    Handles nested groups, newlines and trailing commas, comments, `a as b`, `self` inside
    a group (the group's prefix itself) and `*` (the prefix, binding no name).
    """
    return _expand_rust_use_tree(_strip_rust_comments(use_expr), [])


def _expand_rust_use_tree(expr: str, prefix: list[str]) -> list[tuple[list[str], str | None]]:
    expr = expr.strip()
    if not expr:
        return []
    brace = expr.find("{")
    if brace >= 0:
        close = expr.rfind("}")
        if close < 0:
            return []  # half-edited source without a closing brace: nothing to expand
        head = expr[:brace].strip().rstrip(":")
        inner = expr[brace + 1 : close]
        base = prefix + [s.strip() for s in head.split("::") if s.strip()] if head else prefix
        leaves: list[tuple[list[str], str | None]] = []
        for item in _split_rust_use_items(inner):
            leaves.extend(_expand_rust_use_tree(item, base))
        return leaves

    m = re.search(r"\s+as\s+", expr)
    if m:
        path_txt, local = expr[: m.start()].strip(), expr[m.end() :].strip() or None
    else:
        path_txt, local = expr, None
    segs = [s.strip() for s in path_txt.split("::") if s.strip()]
    if segs and segs[-1] == "*":
        return [(prefix + segs[:-1], None)]
    if segs == ["self"]:
        # Inside a group `self` names the group's prefix itself, binding its own name.
        if not prefix:
            return []
        return [(prefix, local or prefix[-1])]
    if not segs:
        return []
    return [(prefix + segs, local or segs[-1])]


def _rust_module_dir(path: str, file_set: set[str]) -> list[str]:
    """Directory segments a Rust file's `self` resolves under.

    A crate root (`lib.rs`, `main.rs`, `mod.rs`, `build.rs`, or a file directly under
    `tests`/`examples`/`benches`/`bin` when that directory is not itself a module) owns its
    parent directory; any other file `a/b.rs` is the module `a::b`, so `self` is `a/b`.
    """
    parent = os.path.dirname(path)
    base = os.path.basename(path)
    is_crate_root = base in _CRATE_ROOT_FILES
    if not is_crate_root and os.path.basename(parent) in _CRATE_ROOT_DIRS:
        is_crate_root = (
            f"{parent}.rs" not in file_set and f"{parent}/mod.rs" not in file_set
        )
    if is_crate_root:
        return parent.split("/") if parent else []
    return path.removesuffix(".rs").split("/")


def _resolve_rust_use(
    importer: str,
    use_expr: str,
    file_set: set[str],
    add_edge: Callable[[str, str, list[str] | None], None],
    inline_modules: tuple[str, ...] = (),
) -> None:
    for parts, local_name in _rust_use_leaves(use_expr):
        _resolve_rust_use_leaf(importer, parts, local_name, file_set, add_edge, inline_modules)


def _resolve_rust_use_leaf(
    importer: str,
    parts: list[str],
    local_name: str | None,
    file_set: set[str],
    add_edge: Callable[[str, str, list[str] | None], None],
    inline_modules: tuple[str, ...],
) -> None:
    if not parts:
        return
    rest = parts[1:]
    if parts[0] == "crate":
        base_parts = ["src"]
    elif parts[0] in ("self", "super"):
        # Inline `mod x { ... }` bodies are directories under the file's own module dir.
        base_parts = _rust_module_dir(importer, file_set) + list(inline_modules)
        supers = 1 if parts[0] == "super" else 0
        # A leading `self` climbs for each following `super`, same as `super::super`.
        while rest and rest[0] == "super":
            supers += 1
            rest = rest[1:]
        if supers:
            if supers >= len(base_parts):
                return  # climbing above the crate root: no edge
            base_parts = base_parts[: len(base_parts) - supers]
    else:
        return

    # Try longest module prefix matching a file (`src/a/b.rs` or `src/a/b/mod.rs`)
    for cut in range(len(rest), 0, -1):
        mod_rel = "/".join(base_parts + rest[:cut])
        for cand in (f"{mod_rel}.rs", f"{mod_rel}/mod.rs"):
            if cand not in file_set:
                continue
            if cand == importer:
                return  # the leaf names our own module: no edge, and no shorter prefix
            # A leaf that is itself a module file binds no local name; an item inside it does.
            add_edge(importer, cand, [local_name] if local_name and cut < len(rest) else [])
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


def _type_name(text: str) -> str:
    """`*hybrid.Searcher` -> `Searcher`, `: Store` -> `Store`, `&mut Foo` -> `Foo`."""
    for m in _TYPE_NAME.finditer(text):
        if m.group(0) not in _TYPE_QUALIFIERS:
            return re.split(r"\.|::", m.group(0))[-1]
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


def _declared_types(root: Any, data: bytes) -> dict[str, str]:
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
        typ = _type_name(_node_text(type_node, data))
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
    file_import_names: dict[str, set[str]],
    tl_lookup: dict[tuple[str, str], str],
    method_lookup: dict[tuple[str, str, str], str],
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
    declared = _declared_types(tree.root_node, data)
    edges: list[CallEdge] = []
    seen: set[tuple[str, str]] = set()

    def add_edge(caller: str, callee: str) -> None:
        if caller and callee and caller != callee and (caller, callee) not in seen:
            seen.add((caller, callee))
            edges.append(CallEdge(caller_path=caller, callee_path=callee))

    def resolve_callee(
        callee_name: str, obj_name: str, class_ctx: str, recv_var: str = ""
    ) -> str | None:
        is_self = obj_name in _SELF_RECEIVERS or (bool(recv_var) and obj_name == recv_var)

        def across(cands: list[str]) -> tuple[bool, str]:
            """(ambiguous, hit) for candidate symbol paths gathered from several files.

            One distinct path resolves; several cannot, and the caller must not guess.
            """
            distinct = list(dict.fromkeys(cands))
            if len(distinct) > 1:
                return True, ""
            return False, (distinct[0] if distinct else "")

        def functions_across(targets: set[str], name: str) -> list[str]:
            return [sp for f in targets if (sp := index.functions.get(f, {}).get(name))]

        def methods_across(targets: set[str], cls: str, name: str) -> list[str]:
            return [sp for f in targets if (sp := index.methods.get(f, {}).get((cls, name)))]

        # 1. Bare call of an explicitly imported symbol (`import { recordEntry } from './ledger'`)
        #    or a Java/Kotlin static import (`import static x.RepositoryUtils.toContainsLike`)
        if not obj_name and callee_name in file_import_names:
            targets = file_import_names[callee_name]
            if len(targets) == 1:
                tgt_file = next(iter(targets))
                hit = index.functions.get(tgt_file, {}).get(callee_name)
                hit = hit or _unique(index.methods_by_name.get(tgt_file, {}).get(callee_name, []))
                if hit:
                    return hit
            else:
                # The name names several files (#1523): only a function that is unambiguous
                # across them resolves. No name-only method fallback, and two different
                # definitions stop here instead of falling through to a later step.
                ambiguous, hit = across(functions_across(targets, callee_name))
                if ambiguous:
                    return None
                if hit:
                    return hit
        # 2. Call qualified by an imported module, package or class (`ledger.recordEntry`,
        #    `cli.CLIError`, `Foo.bar` after `import x.Foo`)
        if obj_name and not is_self and obj_name in file_import_names:
            targets = file_import_names[obj_name]
            if len(targets) == 1:
                tgt_file = next(iter(targets))
                hit = index.functions.get(tgt_file, {}).get(callee_name)
                hit = hit or index.methods.get(tgt_file, {}).get((obj_name, callee_name))
                return hit or _unique(index.methods_by_name.get(tgt_file, {}).get(callee_name, []))
            # An ambiguous import (#1523): a Java/Kotlin qualified call can only mean the exact
            # method on that name, never a top-level function; Go names functions only; elsewhere
            # functions come first, then the exact method.
            if lang in _JVM_LANGS:
                ambiguous, hit = across(methods_across(targets, obj_name, callee_name))
                return None if ambiguous else (hit or None)
            ambiguous, hit = across(functions_across(targets, callee_name))
            if ambiguous:
                return None
            if hit or lang == "go":
                return hit or None
            ambiguous, hit = across(methods_across(targets, obj_name, callee_name))
            return None if ambiguous else (hit or None)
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

    def extract_call_target(call_node: Any) -> tuple[str, str]:
        """Return (callee_name, qualifier_obj_name) from a call AST node."""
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
            return parts[1].strip(), parts[0].rsplit("::", 1)[-1].strip()
        if "->" in raw:
            parts = raw.rsplit("->", 1)
            return parts[1].strip(), parts[0].rsplit("->", 1)[-1].strip()
        if "." in raw:
            parts = raw.rsplit(".", 1)
            return parts[1].strip(), parts[0].rsplit(".", 1)[-1].strip()
        return raw, ""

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
            callee_name, obj_name = extract_call_target(node)
            if callee_name:
                target = resolve_callee(callee_name, obj_name, next_class, next_recv)
                if target:
                    add_edge(next_caller, target)

        for ch in node.children:
            walk(ch, caller_sym=next_caller, class_ctx=next_class, recv_var=next_recv)

    walk(tree.root_node)
    return edges
