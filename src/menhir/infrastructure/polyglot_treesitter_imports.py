"""Polyglot import extraction.

Part of menhir.infrastructure.polyglot_treesitter; re-exported by that facade.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from menhir.infrastructure.project_scanner_core import FileEntry, ImportEdge
from menhir.infrastructure.polyglot_treesitter_bindings import (
    DEFAULT_EXPORT, FileImports, ImportTarget, Scope,
)
from menhir.infrastructure.polyglot_treesitter_fields import class_field_table
from menhir.infrastructure.polyglot_treesitter_core import (
    _TS_JS_LANGS, _JVM_LANGS, _C_CPP_LANGS, is_treesitter_available, lang_for_path, _parse_tree, _node_text, _child_text_by_field, _first_child_of_types,
)
from menhir.infrastructure.polyglot_treesitter_rust import bind_rust_imports
from menhir.infrastructure.polyglot_treesitter_symbols import _read_go_module_path

if TYPE_CHECKING:
    from tree_sitter import Node


def _resolve_ts_js_specifier(
    importer: str, specifier: str, file_set: set[str]
) -> str | None:
    if not specifier.startswith("."):
        return None
    base_dir = os.path.dirname(importer)
    joined = os.path.normpath(os.path.join(base_dir, specifier)).replace("\\", "/")
    if joined.startswith("./"):
        joined = joined[2:]
    candidates = [joined]
    # Strip .js/.mjs/.cjs mapped to .ts/.tsx in ESM TypeScript projects
    stem = re.sub(r"\.(mjs|cjs|js|jsx)$", "", joined)
    for ext in (".ts", ".tsx", ".mts", ".js", ".jsx", ".mjs"):
        candidates.append(joined + ext)
        if stem != joined:
            candidates.append(stem + ext)
    for idx in ("index.ts", "index.tsx", "index.js", "index.jsx"):
        candidates.append(f"{joined}/{idx}")
    for cand in candidates:
        if cand in file_set and cand != importer:
            return cand
    return None


def _extract_ts_js_imports_from_tree(
    tree: Any, data: bytes
) -> list[tuple[str, list[str]]]:
    """Return list of (specifier, [local_imported_names])."""
    out: list[tuple[str, list[str]]] = []

    def walk(node: Any) -> None:
        nt = node.type
        if nt in ("import_statement", "export_statement"):
            src = node.child_by_field_name("source")
            if src is not None:
                spec = _node_text(src, data).strip().strip("'\"")
                names: list[str] = []
                _collect_ts_import_names(node, data, names)
                out.append((spec, names))
            return
        if nt == "call_expression":
            fn = node.child_by_field_name("function")
            if fn is not None and _node_text(fn, data).strip() == "require":
                args = node.child_by_field_name("arguments")
                if args is not None:
                    for ch in args.children:
                        if ch.type == "string":
                            spec = _node_text(ch, data).strip().strip("'\"")
                            out.append((spec, []))
                            break
        for ch in node.children:
            walk(ch)

    walk(tree.root_node)
    return out


def _collect_ts_import_names(node: Any, data: bytes, names: list[str]) -> None:
    if node.type == "import_specifier":
        alias = node.child_by_field_name("alias")
        name = node.child_by_field_name("name")
        target = alias or name
        if target is not None:
            names.append(_node_text(target, data).strip())
        return
    if node.type == "identifier" and node.parent is not None and node.parent.type == "import_clause":
        names.append(_node_text(node, data).strip())
        return
    for ch in node.children:
        _collect_ts_import_names(ch, data, names)


_TS_DECLARATION_NODES = frozenset({
    "function_declaration", "generator_function_declaration", "class_declaration",
})
_TS_DECLARED_NODES = _TS_DECLARATION_NODES | frozenset({"lexical_declaration", "variable_declaration"})
_TS_FUNCTION_VALUES = frozenset({
    "arrow_function", "function_expression", "function", "generator_function",
})


def _ts_js_default_export_name(root: Node, data: bytes) -> str:
    """The local function or class a TS/JS file default-exports, `""` when it exports anything else.

    `export default function f`, `export default class C`, `export default f` and
    `export { C as default }` name a local function or class declaration. An object literal, an
    instance, an anonymous default, a re-export and a file without a default export name nothing.
    """
    declared = _ts_js_declared_names(root, data)
    for child in root.children:
        if child.type != "export_statement":
            continue
        name = _ts_js_default_export_of(child, data)
        if name:
            return name if name in declared else ""
    return ""


def _ts_js_declared_names(root: Node, data: bytes) -> set[str]:
    """The functions and classes a TS/JS file declares at its top level, exported or not."""
    names: set[str] = set()
    for child in root.children:
        for node in _ts_js_declarations(child):
            names |= _ts_js_declaration_names(node, data)
    return names


def _ts_js_declarations(node: Node) -> list[Node]:
    """The declaration nodes *node* holds, an `export` wrapper unwrapped."""
    if node.type == "export_statement":
        return [child for child in node.children if child.type in _TS_DECLARED_NODES]
    return [node] if node.type in _TS_DECLARED_NODES else []


def _ts_js_declaration_names(node: Node, data: bytes) -> set[str]:
    """The names a declaration node gives to a function or a class."""
    if node.type in _TS_DECLARATION_NODES:
        name = _child_text_by_field(node, "name", data)
        return {name} if name else set()
    return {
        name
        for decl in node.children
        if decl.type == "variable_declarator" and _ts_js_function_value(decl)
        for name in (_child_text_by_field(decl, "name", data),)
        if name
    }


def _ts_js_function_value(declarator: Node) -> bool:
    """Whether a declarator's value is a function written where it is declared."""
    value = declarator.child_by_field_name("value")
    return value is not None and value.type in _TS_FUNCTION_VALUES


def _ts_js_default_export_of(node: Node, data: bytes) -> str:
    """The name a TS/JS `export ... default` statement writes, `""` when it writes none."""
    if node.child_by_field_name("source") is not None:
        return ""
    if any(child.type == "default" for child in node.children):
        return _ts_js_default_value_name(node, data)
    return _ts_js_default_specifier_name(node, data)


def _ts_js_default_value_name(node: Node, data: bytes) -> str:
    """The name of `export default function f` / `class C` / `f`, `""` for any other value."""
    for child in node.children:
        if child.type in _TS_DECLARATION_NODES:
            return _child_text_by_field(child, "name", data)
    value = node.child_by_field_name("value")
    if value is not None and value.type == "identifier":
        return _node_text(value, data).strip()
    return ""


def _ts_js_default_specifier_name(node: Node, data: bytes) -> str:
    """The name `export { C as default }` renames, `""` when the clause names no default."""
    clause = _first_child_of_types(node, ("export_clause",))
    for spec in clause.children if clause is not None else ():
        if spec.type != "export_specifier":
            continue
        if _child_text_by_field(spec, "alias", data) == "default":
            return _child_text_by_field(spec, "name", data)
    return ""


_TS_REQUIRE_TOP_LEVEL = frozenset(("lexical_declaration", "variable_declaration", "export_statement"))


def _ts_js_require_scope(declarator: Node) -> Scope:
    """File scope `()` for a top-level require; a function/block require gets its own key."""
    node = declarator.parent
    while node is not None and node.type != "program":
        if node.type not in _TS_REQUIRE_TOP_LEVEL:
            return ("require", str(declarator.start_byte))
        node = node.parent
    return ()


def _collect_ts_js_bindings(tree: Node, data: bytes) -> list[tuple[Scope, str, list[tuple[str, str]]]]:
    """Return `(scope, specifier, [(local name, defined name)])`; `""` defined names the module.

    `{a as b}` binds b -> a, `* as ns` binds ns -> the module, a default import binds the local
    name to the target file's default export, `const f = require('./m').f` binds f -> f of './m',
    `require('./m').f()` binds the module as it is written, and `export ... from` binds nothing.
    """
    out: list[tuple[Scope, str, list[tuple[str, str]]]] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type == "import_statement":
            src = node.child_by_field_name("source")
            names = _ts_import_clause_bindings(node, data)
            if src is not None and names:
                out.append(((), _node_text(src, data).strip().strip("'\""), names))
            continue
        if node.type == "variable_declarator":
            spec, member = _require_specifier(node, data)
            names = _require_pattern_bindings(node.child_by_field_name("name"), data, member)
            if spec and names:
                out.append((_ts_js_require_scope(node), spec, names))
        elif node.type == "call_expression":
            called = _require_member_call(node, data)
            if called:
                out.append(((), called[0], [(called[1], "")]))
        stack.extend(node.children)
    return out


def _ts_import_clause_bindings(node: Node, data: bytes) -> list[tuple[str, str]]:
    clause = _first_child_of_types(node, ("import_clause",))
    if clause is None:
        return []
    out: list[tuple[str, str]] = []
    for child in clause.children:
        if child.type == "identifier":
            local = _node_text(child, data).strip()
            out.append((local, DEFAULT_EXPORT))
        elif child.type == "namespace_import":
            ident = _first_child_of_types(child, ("identifier",))
            if ident is not None:
                out.append((_node_text(ident, data).strip(), ""))
        elif child.type == "named_imports":
            for spec in child.children:
                if spec.type == "import_specifier":
                    defined = _child_text_by_field(spec, "name", data)
                    local = _child_text_by_field(spec, "alias", data) or defined
                    out.append((local, defined))
    return out


def _require_specifier(declarator: Node, data: bytes) -> tuple[str, str]:
    """`(specifier, member)` of `const x = require('./x')` / `= require('./x').foo`, else `("", "")`.

    The member is the property a `require('./x').foo` reads; `""` means the module itself.
    """
    value = declarator.child_by_field_name("value")
    if value is not None and value.type == "member_expression":
        spec = _require_call_specifier(value.child_by_field_name("object"), data)
        member = _child_text_by_field(value, "property", data)
        return (spec, member) if spec else ("", "")
    return _require_call_specifier(value, data), ""


def _require_call_specifier(node: Node | None, data: bytes) -> str:
    """The specifier of a `require('./x')` call node, `""` when *node* is not such a call."""
    if node is None or node.type != "call_expression":
        return ""
    fn = node.child_by_field_name("function")
    if fn is None or _node_text(fn, data).strip() != "require":
        return ""
    args = node.child_by_field_name("arguments")
    for child in args.children if args is not None else ():
        if child.type == "string":
            return _node_text(child, data).strip().strip("'\"")
    return ""


def _require_member_call(node: Node, data: bytes) -> tuple[str, str] | None:
    """`(specifier, module name)` of a `require('./m').foo()` call, None for any other call.

    The module name is the `require('./m')` call as written, which the call reads `foo` off.
    """
    fn = node.child_by_field_name("function")
    if fn is None or fn.type != "member_expression":
        return None
    obj = fn.child_by_field_name("object")
    spec = _require_call_specifier(obj, data)
    return (spec, _node_text(obj, data).strip()) if spec else None


def _require_pattern_bindings(
    name_node: Node | None, data: bytes, member: str = ""
) -> list[tuple[str, str]]:
    """`const foo = require(x)` names the module and foo itself; `{a, b: c}` names a and c.

    `const foo = require(x).member` names that member only: it binds as `{member: foo}` would.
    """
    if name_node is None:
        return []
    if name_node.type == "identifier":
        local = _node_text(name_node, data).strip()
        if member:
            return [(local, member)]
        return [(local, ""), (local, local)]
    if name_node.type != "object_pattern" or member:
        return []
    out: list[tuple[str, str]] = []
    for child in name_node.children:
        if child.type == "shorthand_property_identifier_pattern":
            local = _node_text(child, data).strip()
            out.append((local, local))
        elif child.type == "pair_pattern":
            defined = _child_text_by_field(child, "key", data)
            local = _child_text_by_field(child, "value", data)
            if defined and local:
                out.append((local, defined))
    return out


def _extract_jvm_imports(tree: Node, data: bytes) -> tuple[str, list[tuple[str, str]]]:
    """Return `(package, [(import path, alias)])`; the alias of an `import ... as g` is `g`."""
    package = ""
    imports: list[tuple[str, str]] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in ("package_header", "package_declaration"):
            m = re.search(r"package\s+([A-Za-z0-9_.]+)", _node_text(node, data))
            if m:
                package = m.group(1)
            continue
        if node.type in ("import_header", "import_declaration"):
            m = _JVM_IMPORT.search(_node_text(node, data))
            if m:
                imports.append((m.group(1), m.group(2) or ""))
            continue
        stack.extend(node.children)
    return package, imports


_JVM_IMPORT = re.compile(
    r"import\s+(?:static\s+)?([A-Za-z0-9_.*]+)(?:\s+as\s+([A-Za-z_][A-Za-z0-9_]*))?"
)


def _extract_jvm_package_and_imports(
    tree: Any, data: bytes, lang: str
) -> tuple[str, list[str]]:
    package, imports = _extract_jvm_imports(tree, data)
    return package, [path for path, _alias in imports]


_JAVA_TYPE_NODES = frozenset({
    "class_declaration", "interface_declaration", "enum_declaration",
    "record_declaration", "annotation_type_declaration",
})
_KOTLIN_TYPE_NODES = frozenset({"class_declaration", "object_declaration"})


def _jvm_top_level_types(root: Node, data: bytes, lang: str) -> set[str]:
    """The type names a Java or Kotlin file declares directly under the file root.

    Nested types are not included: only the root's children are read.
    """
    if lang == "java":
        names = (
            _child_text_by_field(node, "name", data)
            for node in root.children
            if node.type in _JAVA_TYPE_NODES
        )
    else:
        names = (
            _kotlin_type_name(node, data)
            for node in root.children
            if node.type in _KOTLIN_TYPE_NODES
        )
    return {name for name in names if name}


def _kotlin_type_name(node: Node, data: bytes) -> str:
    """The written name of a Kotlin `class`/`interface`/`object` declaration, else `""`."""
    ident = _first_child_of_types(node, ("type_identifier", "simple_identifier"))
    return _node_text(ident, data).strip() if ident is not None else ""


def _extract_go_imports(tree: Any, data: bytes) -> list[tuple[str, str, bool]]:
    """Return list of (import_path, alias_or_dir_name, alias_was_written)."""
    out: list[tuple[str, str, bool]] = []

    def walk(node: Any) -> None:
        if node.type == "import_spec":
            path_node = node.child_by_field_name("path")
            name_node = node.child_by_field_name("name")
            if path_node is not None:
                imp_path = _node_text(path_node, data).strip().strip('"`')
                alias = _node_text(name_node, data).strip() if name_node is not None else ""
                written = bool(alias)
                if not alias:
                    alias = imp_path.rsplit("/", 1)[-1]
                out.append((imp_path, alias, written))
            return
        for ch in node.children:
            walk(ch)

    walk(tree.root_node)
    return out


def _extract_go_package(tree: Node, data: bytes) -> str:
    """The `package x` clause: `package foo_test` is a different package from `package foo`."""
    clause = _first_child_of_types(tree.root_node, ("package_clause",))
    if clause is None:
        return ""
    ident = _first_child_of_types(clause, ("package_identifier",))
    return _node_text(ident, data).strip() if ident is not None else ""


@dataclass
class _ParsedFiles:
    """Every parsed file's tree plus the lookups the import pass resolves names against."""

    parsed: dict[str, tuple[str, Any, bytes]] = field(default_factory=dict)
    jvm_by_fqn: dict[str, str] = field(default_factory=dict)
    jvm_by_pkg: dict[str, list[str]] = field(default_factory=dict)
    go_by_dir: dict[str, list[str]] = field(default_factory=dict)
    packages: dict[str, str] = field(default_factory=dict)


def _parse_and_index(
    root: Path, files: list[FileEntry], read_text_fn: Callable[[Path], str]
) -> _ParsedFiles:
    """Parse every Tier-1 file once and record the JVM/Go package indexes."""
    index = _ParsedFiles()
    for fe in files:
        lang = lang_for_path(fe.rel_path)
        if lang is None:
            continue
        if lang == "go" and not fe.rel_path.endswith("_test.go"):
            index.go_by_dir.setdefault(os.path.dirname(fe.rel_path), []).append(fe.rel_path)
        try:
            text = read_text_fn(root / fe.rel_path)
        except OSError:
            continue
        parse_lang = "cpp" if lang == "c" and fe.rel_path.lower().endswith(".h") else lang
        tree, data = _parse_tree(text, parse_lang)
        if tree is None:
            continue
        index.parsed[fe.rel_path] = (lang, tree, data)
        if lang in _JVM_LANGS:
            pkg, _ = _extract_jvm_package_and_imports(tree, data, lang)
            stem = os.path.splitext(os.path.basename(fe.rel_path))[0]
            if pkg:
                index.jvm_by_fqn[f"{pkg}.{stem}"] = fe.rel_path
                index.jvm_by_pkg.setdefault(pkg, []).append(fe.rel_path)
                index.packages[fe.rel_path] = pkg
        elif lang == "go":
            pkg = _extract_go_package(tree, data)
            if pkg:
                index.packages[fe.rel_path] = pkg
    return index


def extract_polyglot_imports(
    root: Path,
    files: list[FileEntry],
    read_text_fn: Callable[[Path], str],
) -> tuple[list[ImportEdge], dict[str, FileImports]]:
    """Extract intra-repo ImportEdges and per-file name bindings for all Tier-1 non-Python files.

    A bound local name maps to `ImportTarget`s, not to plain files: one Go package, Kotlin
    package or Java package import binds a name to every file of the package, each holding the
    original name the local name stands for (#1523).
    """
    if not is_treesitter_available():
        return [], {}

    file_set = {f.rel_path for f in files}
    known_files = frozenset(file_set)
    index = _parse_and_index(root, files, read_text_fn)
    go_module = _read_go_module_path(root)
    edges: list[ImportEdge] = []
    seen_edges: set[tuple[str, str]] = set()

    def add_edge(src: str, tgt: str) -> None:
        if not tgt or tgt == src:
            return
        key = (src, tgt)
        if key not in seen_edges:
            seen_edges.add(key)
            edges.append(ImportEdge(source_path=src, target_path=tgt))

    file_imports: dict[str, FileImports] = {}
    for rel_path, (lang, tree, data) in index.parsed.items():
        bound = FileImports(
            package=index.packages.get(rel_path, ""), file_set=known_files
        )
        bound.class_fields = class_field_table(tree.root_node, data, lang)
        if lang in _TS_JS_LANGS:
            bound.default_export = _ts_js_default_export_name(tree.root_node, data)
        file_imports[rel_path] = bound
        _bind_file_imports(
            rel_path, lang, tree, data, file_set, add_edge, bound, index, go_module
        )

    return edges, file_imports


def _bind_file_imports(
    rel_path: str,
    lang: str,
    tree: Node,
    data: bytes,
    file_set: set[str],
    add_edge: Callable[[str, str], None],
    bound: FileImports,
    index: _ParsedFiles,
    go_module: str,
) -> None:
    if lang in _TS_JS_LANGS:
        _bind_ts_js(rel_path, tree, data, file_set, add_edge, bound)
    elif lang in _JVM_LANGS:
        _bind_jvm(rel_path, lang, tree, data, add_edge, bound, index)
    elif lang == "go":
        _bind_go(rel_path, tree, data, add_edge, bound, index, go_module)
    elif lang == "rust":
        bind_rust_imports(rel_path, tree, data, file_set, add_edge, bound)
    elif lang in _C_CPP_LANGS:
        _bind_c(rel_path, tree, data, file_set, add_edge, bound)


def _bind_ts_js(
    rel_path: str, tree: Node, data: bytes, file_set: set[str],
    add_edge: Callable[[str, str], None], bound: FileImports,
) -> None:
    for spec, _names in _extract_ts_js_imports_from_tree(tree, data):
        tgt = _resolve_ts_js_specifier(rel_path, spec, file_set)
        if tgt:
            add_edge(rel_path, tgt)
    for scope, spec, names in _collect_ts_js_bindings(tree, data):
        tgt = _resolve_ts_js_specifier(rel_path, spec, file_set)
        for local, defined in names:
            if tgt:
                bound.bind(scope, local, ImportTarget(tgt, defined))
            else:
                bound.bind_external(scope, local)


def _bind_jvm(
    rel_path: str, lang: str, tree: Node, data: bytes,
    add_edge: Callable[[str, str], None], bound: FileImports, index: _ParsedFiles,
) -> None:
    bound.top_level_types = _jvm_top_level_types(tree.root_node, data, lang)
    _, imports = _extract_jvm_imports(tree, data)
    for path, alias in imports:
        if path.endswith(".*"):
            for tgt in index.jvm_by_pkg.get(path[:-2], ()):
                add_edge(rel_path, tgt)
                bound.open_file((), tgt)
        elif path in index.jvm_by_fqn:
            tgt = index.jvm_by_fqn[path]
            sym = path.rsplit(".", 1)[-1]
            add_edge(rel_path, tgt)
            bound.bind((), alias or sym, ImportTarget(tgt, sym))
        else:
            _bind_jvm_member(rel_path, path, alias, add_edge, bound, index)


def _bind_jvm_member(
    rel_path: str, path: str, alias: str, add_edge: Callable[[str, str], None],
    bound: FileImports, index: _ParsedFiles,
) -> None:
    """`import x.C.m` and `import static x.C.m` bind m to the member m of the class C."""
    parent, sym = path.rsplit(".", 1) if "." in path else ("", path)
    if parent in index.jvm_by_fqn:
        tgt = index.jvm_by_fqn[parent]
        add_edge(rel_path, tgt)
        owner = parent.rsplit(".", 1)[-1]
        bound.bind((), alias or sym, ImportTarget(tgt, sym, owner=owner))
    elif parent in index.jvm_by_pkg:
        for tgt in index.jvm_by_pkg[parent]:
            add_edge(rel_path, tgt)
            bound.bind((), alias or sym, ImportTarget(tgt, sym))
    else:
        bound.bind_external((), alias or sym)


def _bind_go(
    rel_path: str, tree: Node, data: bytes, add_edge: Callable[[str, str], None],
    bound: FileImports, index: _ParsedFiles, go_module: str,
) -> None:
    if rel_path.endswith("_test.go"):
        for tgt in index.go_by_dir.get(os.path.dirname(rel_path), ()):
            add_edge(rel_path, tgt)
    for imp_path, alias, written in _extract_go_imports(tree, data):
        rel_dir = _go_import_dir(imp_path, go_module, index.go_by_dir)
        targets = index.go_by_dir.get(rel_dir, ()) if rel_dir is not None else ()
        if not targets and alias not in (".", "_"):
            bound.bind_external((), alias)
        for tgt in targets:
            add_edge(rel_path, tgt)
            if alias == ".":
                bound.open_file((), tgt)
            elif alias and alias not in ("*", "_"):
                bound.bind((), _go_local_name(alias, tgt, index, written), ImportTarget(tgt, ""))


def _go_local_name(alias: str, target: str, index: _ParsedFiles, written: bool) -> str:
    """A written alias binds itself; an unaliased import binds the declared package name."""
    if written:
        return alias
    return index.packages.get(target, "") or alias


def _go_import_dir(
    imp_path: str, go_module: str, go_by_dir: dict[str, list[str]]
) -> str | None:
    """The repo directory an import path names, or None when no indexed package matches."""
    if go_module and imp_path.startswith(go_module + "/"):
        return imp_path[len(go_module) + 1 :]
    if go_module and imp_path == go_module:
        return ""
    for cand_dir in go_by_dir:
        if cand_dir and imp_path.endswith("/" + cand_dir):
            return cand_dir
    return None


def _bind_c(
    rel_path: str, tree: Node, data: bytes, file_set: set[str],
    add_edge: Callable[[str, str], None], bound: FileImports,
) -> None:
    for inc_path in _extract_c_includes(tree, data):
        tgt = _resolve_c_include(rel_path, inc_path, file_set)
        if not tgt:
            continue
        add_edge(rel_path, tgt)
        bound.open_file((), tgt)
        # A header's companion .c/.cpp holds the definitions the includer reaches (#1077).
        companion = _c_companion(tgt, file_set, rel_path)
        if companion:
            add_edge(rel_path, companion)
            bound.open_file((), companion, companion=True)


def _c_companion(target: str, file_set: set[str], importer: str) -> str:
    """The .c/.cpp implementation beside an included header, when the repo holds one."""
    stem, ext = os.path.splitext(target)
    if ext not in (".h", ".hpp", ".hh", ".hxx"):
        return ""
    for impl_ext in (".c", ".cpp", ".cc", ".cxx"):
        companion = stem + impl_ext
        if companion in file_set and companion != importer:
            return companion
    return ""


def _extract_c_includes(tree: Any, data: bytes) -> list[str]:
    includes: list[str] = []

    def walk(node: Any) -> None:
        if node.type == "preproc_include":
            p_node = node.child_by_field_name("path")
            if p_node is not None:
                raw = _node_text(p_node, data).strip()
                if len(raw) >= 2 and (
                    (raw[0] == '"' and raw[-1] == '"')
                    or (raw[0] == "<" and raw[-1] == ">")
                ):
                    inc = raw[1:-1].strip()
                    if inc:
                        includes.append(inc)
            return
        for ch in node.children:
            walk(ch)

    walk(tree.root_node)
    return includes


def _resolve_c_include(importer: str, inc_path: str, file_set: set[str]) -> str | None:
    inc_norm = inc_path.replace("\\", "/").lstrip("/")
    base_dir = os.path.dirname(importer)
    rel_joined = os.path.normpath(os.path.join(base_dir, inc_norm)).replace("\\", "/")
    if rel_joined.startswith("./"):
        rel_joined = rel_joined[2:]
    for cand in (rel_joined, inc_norm, f"include/{inc_norm}", f"include/uapi/{inc_norm}"):
        if cand in file_set and cand != importer:
            return cand
    suffix = "/" + inc_norm
    matches = [p for p in file_set if p.endswith(suffix) and p != importer]
    if len(matches) == 1:
        return matches[0]
    return None
