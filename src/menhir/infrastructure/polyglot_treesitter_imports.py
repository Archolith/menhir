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
from menhir.infrastructure.polyglot_treesitter_bindings import FileImports, ImportTarget, Scope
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
    name to itself, and `export ... from` binds nothing.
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
            spec = _require_specifier(node, data)
            names = _require_pattern_bindings(node.child_by_field_name("name"), data)
            if spec and names:
                out.append((_ts_js_require_scope(node), spec, names))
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
            out.append((local, local))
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


def _require_specifier(declarator: Node, data: bytes) -> str:
    """The specifier of `const x = require('./x')`, or "" when this is not a require call."""
    value = declarator.child_by_field_name("value")
    if value is None or value.type != "call_expression":
        return ""
    fn = value.child_by_field_name("function")
    if fn is None or _node_text(fn, data).strip() != "require":
        return ""
    args = value.child_by_field_name("arguments")
    for child in args.children if args is not None else ():
        if child.type == "string":
            return _node_text(child, data).strip().strip("'\"")
    return ""


def _require_pattern_bindings(name_node: Node, data: bytes) -> list[tuple[str, str]]:
    """`const foo = require(x)` names the module and foo itself; `{a, b: c}` names a and c."""
    if name_node is None:
        return []
    if name_node.type == "identifier":
        local = _node_text(name_node, data).strip()
        return [(local, ""), (local, local)]
    if name_node.type != "object_pattern":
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


def _extract_go_imports(tree: Any, data: bytes) -> list[tuple[str, str]]:
    """Return list of (import_path, local_alias_or_pkg_name)."""
    out: list[tuple[str, str]] = []

    def walk(node: Any) -> None:
        if node.type == "import_spec":
            path_node = node.child_by_field_name("path")
            name_node = node.child_by_field_name("name")
            if path_node is not None:
                imp_path = _node_text(path_node, data).strip().strip('"`')
                alias = _node_text(name_node, data).strip() if name_node is not None else ""
                if not alias:
                    alias = imp_path.rsplit("/", 1)[-1]
                out.append((imp_path, alias))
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
        _bind_jvm(rel_path, tree, data, add_edge, bound, index)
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
    rel_path: str, tree: Node, data: bytes,
    add_edge: Callable[[str, str], None], bound: FileImports, index: _ParsedFiles,
) -> None:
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
    for imp_path, alias in _extract_go_imports(tree, data):
        rel_dir = _go_import_dir(imp_path, go_module, index.go_by_dir)
        targets = index.go_by_dir.get(rel_dir, ()) if rel_dir is not None else ()
        if not targets and alias not in (".", "_"):
            bound.bind_external((), alias)
        for tgt in targets:
            add_edge(rel_path, tgt)
            if alias == ".":
                bound.open_file((), tgt)
            elif alias and alias not in ("*", "_"):
                bound.bind((), _go_local_name(imp_path, alias, tgt, index), ImportTarget(tgt, ""))


def _go_local_name(imp_path: str, alias: str, target: str, index: _ParsedFiles) -> str:
    """An unaliased import binds the declared package name, which may differ from its directory."""
    if alias != imp_path.rsplit("/", 1)[-1]:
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
            bound.open_file((), companion)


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
