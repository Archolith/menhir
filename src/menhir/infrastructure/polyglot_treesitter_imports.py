"""Polyglot import extraction.

Part of menhir.infrastructure.polyglot_treesitter; re-exported by that facade.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from menhir.infrastructure.project_scanner import FileEntry, ImportEdge
from menhir.infrastructure.polyglot_treesitter_core import (
    _TS_JS_LANGS, _JVM_LANGS, _C_CPP_LANGS, is_treesitter_available, lang_for_path, _parse_tree, _node_text, _child_text_by_field,
)
from menhir.infrastructure.polyglot_treesitter_js import JsModules
from menhir.infrastructure.polyglot_treesitter_resolve import _resolve_rust_use
from menhir.infrastructure.polyglot_treesitter_symbols import _read_go_module_path

if TYPE_CHECKING:
    from tree_sitter import Tree

def _extract_jvm_package_and_imports(
    tree: Any, data: bytes, lang: str
) -> tuple[str, list[str]]:
    package = ""
    imports: list[str] = []

    def walk(node: Any) -> None:
        nonlocal package
        nt = node.type
        if nt in ("package_header", "package_declaration"):
            txt = _node_text(node, data)
            m = re.search(r"package\s+([A-Za-z0-9_.]+)", txt)
            if m:
                package = m.group(1)
            return
        if nt in ("import_header", "import_declaration"):
            txt = _node_text(node, data)
            m = re.search(r"import\s+(?:static\s+)?([A-Za-z0-9_.*]+)", txt)
            if m:
                imports.append(m.group(1))
            return
        for ch in node.children:
            walk(ch)

    walk(tree.root_node)
    return package, imports


def _go_package_name(tree: Tree, data: bytes) -> str:
    """`caddy` for `package caddy`. An import path can end in something else, such as `/v2`."""
    clause = next((c for c in tree.root_node.children if c.type == "package_clause"), None)
    return _node_text(clause.children[-1], data).strip() if clause is not None else ""


def _extract_go_imports(tree: Any, data: bytes) -> list[tuple[str, str]]:
    """Return list of (import_path, the name it is given here or "")."""
    out: list[tuple[str, str]] = []

    def walk(node: Any) -> None:
        if node.type == "import_spec":
            path_node = node.child_by_field_name("path")
            name_node = node.child_by_field_name("name")
            if path_node is not None:
                imp_path = _node_text(path_node, data).strip().strip('"`')
                alias = _node_text(name_node, data).strip() if name_node is not None else ""
                out.append((imp_path, alias))
            return
        for ch in node.children:
            walk(ch)

    walk(tree.root_node)
    return out


def _extract_rust_uses(tree: Any, data: bytes) -> list[str]:
    uses: list[str] = []

    def walk(node: Any) -> None:
        if node.type == "use_declaration":
            txt = _node_text(node, data).strip()
            txt = re.sub(r"^(?:pub(?:\([^)]*\))?\s+)?use\s+", "", txt).rstrip(";").strip()
            if txt:
                uses.append(txt)
            return
        if node.type == "mod_item":
            # External module declaration `mod foo;` (no body block)
            if node.child_by_field_name("body") is None:
                name = _child_text_by_field(node, "name", data)
                if name:
                    uses.append(f"self::{name}")
            return
        for ch in node.children:
            walk(ch)

    walk(tree.root_node)
    return uses


def extract_polyglot_imports(
    root: Path,
    files: list[FileEntry],
    read_text_fn: Callable[[Path], str],
    js_modules: JsModules,
) -> tuple[list[ImportEdge], dict[str, dict[str, str]], dict[str, str]]:
    """Extract intra-repo ImportEdges and local-name maps for all Tier-1 non-Python files.

    The last value names the package of each Go, Java and Kotlin file. Its files use each other without an
    import. In the maps, the name of a Go package from outside the project stands for "".

    TypeScript and JavaScript names go to *js_modules* instead of the map: one can stand for a name
    that another file defines under a different name.
    """
    if not is_treesitter_available():
        return [], {}, {}

    file_set = {f.rel_path for f in files}
    edges: list[ImportEdge] = []
    seen_edges: set[tuple[str, str]] = set()
    import_name_map: dict[str, dict[str, str]] = {}
    packages: dict[str, str] = {}

    # Pre-index JVM files by (package, stem) and Go files by directory
    jvm_by_fqn: dict[str, str] = {}
    jvm_by_pkg: dict[str, list[str]] = {}
    go_by_dir: dict[str, list[str]] = {}
    parsed_cache: dict[str, tuple[str, Any, bytes]] = {}

    for fe in files:
        lang = lang_for_path(fe.rel_path)
        if lang is None:
            continue
        if lang == "go":
            d = os.path.dirname(fe.rel_path)
            if not fe.rel_path.endswith("_test.go"):
                go_by_dir.setdefault(d, []).append(fe.rel_path)
        try:
            text = read_text_fn(root / fe.rel_path)
        except OSError:
            continue
        tree, data = _parse_tree(text, lang)
        if tree is None:
            continue
        parsed_cache[fe.rel_path] = (lang, tree, data)
        if lang in _JVM_LANGS:
            pkg, _ = _extract_jvm_package_and_imports(tree, data, lang)
            stem = os.path.splitext(os.path.basename(fe.rel_path))[0]
            packages[fe.rel_path] = pkg or os.path.dirname(fe.rel_path)
            if pkg:
                jvm_by_fqn[f"{pkg}.{stem}"] = fe.rel_path
                jvm_by_pkg.setdefault(pkg, []).append(fe.rel_path)

        elif lang == "go":  # `foo_test` beside `foo` is a package of its own
            packages[fe.rel_path] = f"{os.path.dirname(fe.rel_path)}/{_go_package_name(tree, data)}"

    go_module = _read_go_module_path(root)

    def add_edge(src: str, tgt: str, local_names: list[str] | None = None) -> None:
        if not tgt or tgt == src:
            return
        key = (src, tgt)
        if key not in seen_edges:
            seen_edges.add(key)
            edges.append(ImportEdge(source_path=src, target_path=tgt))
        if local_names:
            nmap = import_name_map.setdefault(src, {})
            for nm in local_names:
                if nm and nm not in ("*", "_", "."):
                    nmap[nm] = tgt

    for rel_path, (lang, tree, data) in parsed_cache.items():
        if lang in _TS_JS_LANGS:
            for tgt in js_modules.add(rel_path, tree, data):
                add_edge(rel_path, tgt)

        elif lang in _JVM_LANGS:
            _, imps = _extract_jvm_package_and_imports(tree, data, lang)
            for imp in imps:
                if imp.endswith(".*"):
                    pkg = imp[:-2]
                    for tgt in jvm_by_pkg.get(pkg, ()):
                        add_edge(rel_path, tgt)
                elif imp in jvm_by_fqn:
                    add_edge(rel_path, jvm_by_fqn[imp], [imp.rsplit(".", 1)[-1]])
                else:
                    # Importing a symbol inside a class/file: com.example.AuthKt.verify -> com.example.AuthKt
                    parent_fqn = imp.rsplit(".", 1)[0] if "." in imp else ""
                    sym_name = imp.rsplit(".", 1)[-1]
                    if parent_fqn in jvm_by_fqn:
                        add_edge(rel_path, jvm_by_fqn[parent_fqn], [sym_name])
                    elif parent_fqn in jvm_by_pkg:
                        for tgt in jvm_by_pkg[parent_fqn]:
                            add_edge(rel_path, tgt, [sym_name])

        elif lang == "go":
            # Same-package tests (`foo_test.go` in same dir as `foo.go`) implicitly depend on pkg files
            if rel_path.endswith("_test.go"):
                d = os.path.dirname(rel_path)
                for tgt in go_by_dir.get(d, ()):
                    add_edge(rel_path, tgt)
            for imp_path, alias in _extract_go_imports(tree, data):
                rel_dir = ""
                if go_module and imp_path.startswith(go_module + "/"):
                    rel_dir = imp_path[len(go_module) + 1 :]
                elif go_module and imp_path == go_module:
                    rel_dir = ""
                else:
                    # Fallback: suffix match against repo directories
                    for cand_dir in go_by_dir:
                        if cand_dir and imp_path.endswith("/" + cand_dir):
                            rel_dir = cand_dir
                            break
                    else:
                        if alias not in ("_", "."):  # a package from elsewhere: known, and not in the project
                            import_name_map.setdefault(rel_path, {})[alias or imp_path.rsplit("/", 1)[-1]] = ""
                        continue
                for tgt in go_by_dir.get(rel_dir, ()):
                    add_edge(rel_path, tgt, [alias or packages.get(tgt, "").rsplit("/", 1)[-1]])

        elif lang == "rust":
            for use_expr in _extract_rust_uses(tree, data):
                _resolve_rust_use(rel_path, use_expr, file_set, add_edge)

        elif lang in _C_CPP_LANGS:
            for inc_path in _extract_c_includes(tree, data):
                tgt = _resolve_c_include(rel_path, inc_path, file_set)
                if tgt:
                    add_edge(rel_path, tgt)
                    # Link companion .c/.cpp implementation file when a header is included
                    # (common in C/Linux kernel subsystems where declarations live in .h and
                    # definitions live in sibling .c).
                    stem, ext = os.path.splitext(tgt)
                    if ext in (".h", ".hpp", ".hh", ".hxx"):
                        for impl_ext in (".c", ".cpp", ".cc", ".cxx"):
                            companion = stem + impl_ext
                            if companion in file_set and companion != rel_path:
                                add_edge(rel_path, companion)
                                break

    return edges, import_name_map, packages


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
