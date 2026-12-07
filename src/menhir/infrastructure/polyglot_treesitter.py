"""Pure-Python Tree-sitter polyglot structural extractor (#1077).

Extracts deterministic IMPORTS, SYMBOLS (classes/interfaces/structs/functions/methods),
and intra-project CALLS edges for Tier-1 non-Python languages using MIT-licensed
`tree-sitter` and `tree-sitter-language-pack` (zero external LSP or compiler binaries):

  - TypeScript / TSX / JavaScript / JSX
  - Kotlin / Java
  - Go
  - Rust
  - C / C++

Attribution:
  Polyglot Tree-sitter structural-extraction architecture and multi-language AST node
  mapping patterns adapted in part from DeusData/codebase-memory-mcp (MIT License,
  https://github.com/DeusData/codebase-memory-mcp), using `tree-sitter` (MIT) and
  `tree-sitter-language-pack` (MIT). See the repository NOTICE for the license text.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from menhir.infrastructure.project_scanner import (
    CallEdge,
    FileEntry,
    ImportEdge,
    SymbolEntry,
)

logger = logging.getLogger(__name__)

_MAX_SYMBOLS_PER_FILE = 60

#: File extension -> tree-sitter-language-pack language name.
EXT_TO_LANG: dict[str, str] = {
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".kt": "kotlin",
    ".kts": "kotlin",
    ".java": "java",
    ".go": "go",
    ".rs": "rust",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".hxx": "cpp",
}

_TS_JS_LANGS = frozenset({"typescript", "tsx", "javascript"})
_JVM_LANGS = frozenset({"kotlin", "java"})
_C_CPP_LANGS = frozenset({"c", "cpp"})

#: Receivers that mean "this object" (TS/JS/Java/Kotlin/C++ `this`, Rust `self` / `Self`).
#: Go has no keyword; the method's receiver variable is added per method.
_SELF_RECEIVERS = frozenset({"this", "self", "Self"})
#: Languages where a bare `foo()` inside a class body calls that class's own method.
_IMPLICIT_THIS_LANGS = frozenset({"java", "kotlin", "c", "cpp"})

#: Build output, not source: symbols from these are noise (`cytoscape.min.js` alone gave 60).
_MINIFIED_SUFFIXES = (".min.js", ".min.mjs", ".min.cjs", ".bundle.js")
#: A file this long whose lines average this wide is treated as minified whatever its name.
_MINIFIED_MIN_CHARS = 20_000
_MINIFIED_MEAN_LINE = 300

_PARSERS: dict[str, Any] = {}
_TS_AVAILABLE: bool | None = None


def is_treesitter_available() -> bool:
    """True when `tree_sitter_language_pack` is importable in this environment."""
    global _TS_AVAILABLE
    if _TS_AVAILABLE is None:
        try:
            import tree_sitter_language_pack  # noqa: F401

            _TS_AVAILABLE = True
        except ImportError:
            _TS_AVAILABLE = False
    return _TS_AVAILABLE


def lang_for_path(rel_path: str) -> str | None:
    """Return the Tree-sitter language id for *rel_path*, or None if unsupported."""
    if rel_path.lower().endswith(_MINIFIED_SUFFIXES):
        return None
    ext = os.path.splitext(rel_path)[1].lower()
    return EXT_TO_LANG.get(ext)


def _get_parser(lang: str) -> Any | None:
    if not is_treesitter_available():
        return None
    if lang in _PARSERS:
        return _PARSERS[lang]
    try:
        from tree_sitter_language_pack import get_parser

        parser = get_parser(lang)
        _PARSERS[lang] = parser
        return parser
    except Exception as exc:  # pragma: no cover - defensive guard
        logger.debug("tree-sitter parser unavailable for %s: %s", lang, exc)
        _PARSERS[lang] = None
        return None


def _looks_minified(text: str) -> bool:
    return (
        len(text) >= _MINIFIED_MIN_CHARS
        and len(text) / (text.count("\n") + 1) >= _MINIFIED_MEAN_LINE
    )


def _parse_tree(text: str, lang: str) -> tuple[Any | None, bytes]:
    if _looks_minified(text):
        return None, b""
    parser = _get_parser(lang)
    if parser is None:
        return None, b""
    data = text.encode("utf-8", errors="replace")
    try:
        return parser.parse(data), data
    except Exception as exc:  # pragma: no cover
        logger.debug("tree-sitter parse failed for %s: %s", lang, exc)
        return None, b""


def _node_text(node: Any, data: bytes) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _first_line(node: Any, data: bytes) -> str:
    raw = _node_text(node, data)
    line = raw.splitlines()[0].strip() if raw else ""
    return line[:160]


def _child_text_by_field(node: Any, field: str, data: bytes) -> str:
    child = node.child_by_field_name(field)
    return _node_text(child, data).strip() if child is not None else ""


def _first_child_of_types(node: Any, types: tuple[str, ...]) -> Any | None:
    for child in node.children:
        if child.type in types:
            return child
    return None


def _sym_path(sym: SymbolEntry) -> str:
    if sym.parent:
        return f"{sym.file_path}::{sym.parent}.{sym.name}"
    return f"{sym.file_path}::{sym.name}"


# ---------------------------------------------------------------------------
# Symbol Extraction
# ---------------------------------------------------------------------------


def extract_polyglot_symbols(
    text: str, rel_path: str, lang: str
) -> tuple[list[SymbolEntry], bool]:
    """Extract classes/structs/interfaces/functions/methods for *rel_path*."""
    tree, data = _parse_tree(text, lang)
    if tree is None:
        return [], False

    symbols: list[SymbolEntry] = []
    truncated = False

    def add_sym(
        name: str, kind: str, node: Any, parent: str = ""
    ) -> bool:
        nonlocal truncated
        if not name:
            return True
        if len(symbols) >= _MAX_SYMBOLS_PER_FILE:
            truncated = True
            return False
        symbols.append(
            SymbolEntry(
                file_path=rel_path,
                name=name,
                kind=kind,
                line_no=node.start_point[0] + 1,
                signature=_first_line(node, data),
                docstring="",
                parent=parent,
            )
        )
        return True

    def walk(node: Any, class_ctx: str = "") -> None:
        if truncated:
            return
        nt = node.type

        if lang in _TS_JS_LANGS:
            if nt in ("class_declaration", "class", "interface_declaration", "type_alias_declaration", "enum_declaration"):
                name = _child_text_by_field(node, "name", data)
                if add_sym(name, "class", node, parent=class_ctx):
                    for ch in node.children:
                        walk(ch, class_ctx=name or class_ctx)
                return
            if nt in ("function_declaration", "generator_function_declaration"):
                name = _child_text_by_field(node, "name", data)
                add_sym(name, "method" if class_ctx else "function", node, parent=class_ctx)
                return
            if nt == "method_definition":
                name = _child_text_by_field(node, "name", data)
                if name and name != "constructor":
                    add_sym(name, "method", node, parent=class_ctx)
                return
            if nt == "variable_declarator" and not class_ctx:
                val = node.child_by_field_name("value")
                if val is not None and val.type in ("arrow_function", "function_expression", "function"):
                    name = _child_text_by_field(node, "name", data)
                    add_sym(name, "function", node)
                    return

        elif lang == "kotlin":
            if nt in ("class_declaration", "object_declaration", "interface_declaration"):
                ident = _first_child_of_types(node, ("type_identifier", "simple_identifier"))
                name = _node_text(ident, data).strip() if ident is not None else ""
                if add_sym(name, "class", node, parent=class_ctx):
                    for ch in node.children:
                        walk(ch, class_ctx=name or class_ctx)
                return
            if nt == "function_declaration":
                ident = _first_child_of_types(node, ("simple_identifier",))
                name = _node_text(ident, data).strip() if ident is not None else ""
                add_sym(name, "method" if class_ctx else "function", node, parent=class_ctx)
                return

        elif lang == "java":
            if nt in ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration"):
                name = _child_text_by_field(node, "name", data)
                if add_sym(name, "class", node, parent=class_ctx):
                    for ch in node.children:
                        walk(ch, class_ctx=name or class_ctx)
                return
            if nt == "method_declaration":
                name = _child_text_by_field(node, "name", data)
                add_sym(name, "method", node, parent=class_ctx)
                return

        elif lang == "go":
            if nt == "type_spec":
                name = _child_text_by_field(node, "name", data)
                add_sym(name, "class", node)
                return
            if nt == "function_declaration":
                name = _child_text_by_field(node, "name", data)
                add_sym(name, "function", node)
                return
            if nt == "method_declaration":
                name = _child_text_by_field(node, "name", data)
                recv = node.child_by_field_name("receiver")
                parent = _extract_go_receiver_type(recv, data) if recv is not None else ""
                add_sym(name, "method", node, parent=parent)
                return

        elif lang == "rust":
            if nt in ("struct_item", "enum_item", "trait_item"):
                name = _child_text_by_field(node, "name", data)
                add_sym(name, "class", node)
                return
            if nt == "impl_item":
                t_node = node.child_by_field_name("type")
                impl_type = _extract_rust_type_name(t_node, data) if t_node is not None else ""
                for ch in node.children:
                    walk(ch, class_ctx=impl_type or class_ctx)
                return
            if nt == "function_item":
                name = _child_text_by_field(node, "name", data)
                add_sym(name, "method" if class_ctx else "function", node, parent=class_ctx)
                return

        elif lang in _C_CPP_LANGS:
            if nt in ("struct_specifier", "union_specifier", "enum_specifier", "class_specifier"):
                if node.child_by_field_name("body") is not None:
                    name = _child_text_by_field(node, "name", data)
                    if add_sym(name, "class", node, parent=class_ctx):
                        if lang == "cpp":
                            for ch in node.children:
                                walk(ch, class_ctx=name or class_ctx)
                    return
            if nt == "function_definition":
                decl = node.child_by_field_name("declarator")
                fn_name, qual_cls = _extract_c_declarator_name(decl, data)
                parent = qual_cls or class_ctx
                add_sym(fn_name, "method" if parent else "function", node, parent=parent)
                return

        for ch in node.children:
            walk(ch, class_ctx=class_ctx)

    walk(tree.root_node)
    return symbols, truncated


def _extract_c_declarator_name(decl_node: Any, data: bytes) -> tuple[str, str]:
    """Unwrap nested C/C++ declarators to return ``(func_name, qualifier_class)``."""
    cur = decl_node
    for _ in range(12):
        if cur is None:
            return "", ""
        ct = cur.type
        if ct in ("identifier", "field_identifier"):
            return _node_text(cur, data).strip(), ""
        if ct == "qualified_identifier":
            raw = _node_text(cur, data).strip()
            if "::" in raw:
                cls_part, fn_part = raw.rsplit("::", 1)
                return fn_part.strip(), cls_part.rsplit("::", 1)[-1].strip()
            return raw, ""
        inner = cur.child_by_field_name("declarator")
        if inner is not None:
            cur = inner
            continue
        found = _first_child_of_types(
            cur,
            (
                "function_declarator",
                "pointer_declarator",
                "reference_declarator",
                "parenthesized_declarator",
                "qualified_identifier",
                "field_identifier",
                "identifier",
            ),
        )
        if found is None or found is cur:
            break
        cur = found
    return "", ""


def _extract_go_receiver_name(recv_node: Any, data: bytes) -> str:
    """`(s *Store)` -> `s`; an unnamed receiver `(*Store)` -> ``."""
    m = re.match(r"\(\s*([A-Za-z_][A-Za-z0-9_]*)\s+\*?\s*[A-Za-z_]", _node_text(recv_node, data))
    return m.group(1) if m else ""


def _extract_go_receiver_type(recv_node: Any, data: bytes) -> str:
    txt = _node_text(recv_node, data)
    m = re.search(r"\*?\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?:\[.*?\])?\s*\)", txt)
    return m.group(1) if m else ""


def _extract_rust_type_name(type_node: Any, data: bytes) -> str:
    txt = _node_text(type_node, data).strip()
    m = re.match(r"([A-Za-z_][A-Za-z0-9_]*)", txt)
    return m.group(1) if m else ""


# ---------------------------------------------------------------------------
# Import Extraction & Resolution
# ---------------------------------------------------------------------------


def _read_go_module_path(root: Path) -> str:
    gomod = root / "go.mod"
    if not gomod.is_file():
        return ""
    try:
        for line in gomod.read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^\s*module\s+(\S+)", line)
            if m:
                return m.group(1).strip()
    except OSError:
        return ""
    return ""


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


def _tree_has_error(tree: Any) -> bool:
    """True when tree-sitter recovered from syntax errors: imports after them may be lost."""
    try:
        return bool(tree.root_node.has_error)
    except Exception:  # noqa: BLE001 -- an unknown tree is not a clean one
        return True


#: Target group -> groups whose files can import it but whose imports are never extracted
#: (#911). A later extractor for one of these must remove it from this table.
CROSS_GROUP_IMPORTERS: dict[str, tuple[str, ...]] = {
    "js/ts": (
        "unsupported:.vue",
        "unsupported:.svelte",
        "unsupported:.astro",
        "unsupported:.mdx",
    ),
    "python": ("unsupported:.ipynb",),
}


def import_group_for_path(rel_path: str) -> str:
    """The import-coverage group of *rel_path* (#911): files that can import each other.

    `python`; `js/ts` (.js .jsx .mjs .cjs .ts .tsx ...); `jvm` (Java + Kotlin); `c/cpp` (headers
    are shared between them); every other Tier-1 language by itself; and `unsupported:<ext>` for
    an extension no extractor handles, whose importers are never known. A file whose extension
    maps to a language stays in that language's group even when `lang_for_path` rejects it
    (minified bundles such as `x.min.js`): its import status is `unsupported`, so it counts as
    incomplete in its group and caveats that group's targets (fail closed). The scan's coverage
    write and the blast-radius read both use this one function.
    """
    ext = os.path.splitext(rel_path)[1].lower()
    if ext == ".py":
        return "python"
    lang = lang_for_path(rel_path) or EXT_TO_LANG.get(ext)
    if lang is None:
        return f"unsupported:{ext or '(no extension)'}"
    if lang in _TS_JS_LANGS:
        return "js/ts"
    if lang in _JVM_LANGS:
        return "jvm"
    if lang in _C_CPP_LANGS:
        return "c/cpp"
    return lang


def extract_polyglot_imports(
    root: Path,
    files: list[FileEntry],
    read_text_fn: Callable[[Path], str],
    states: dict[str, str] | None = None,
) -> tuple[list[ImportEdge], dict[str, dict[str, str]]]:
    """Extract intra-repo ImportEdges and local-name maps for all Tier-1 non-Python files.

    *states*, when given, receives an import-extraction state for every Tier-1 file this call
    looked at (#911): `read` (clean tree), `partial` (tree with syntax errors, so some imports
    may be missing), `failed` (unreadable, or no tree came back) or `unsupported` (no parser
    for the language). With tree-sitter missing it stays empty: the scanner stamps those files
    `unsupported`.
    """
    if not is_treesitter_available():
        return [], {}

    file_set = {f.rel_path for f in files}
    edges: list[ImportEdge] = []
    seen_edges: set[tuple[str, str]] = set()
    import_name_map: dict[str, dict[str, str]] = {}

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
            if states is not None:
                states[fe.rel_path] = "failed"
            continue
        tree, data = _parse_tree(text, lang)
        if tree is None:
            if states is not None:
                states[fe.rel_path] = "unsupported" if _get_parser(lang) is None else "failed"
            continue
        parsed_cache[fe.rel_path] = (lang, tree, data)
        if states is not None:
            states[fe.rel_path] = "partial" if _tree_has_error(tree) else "read"
        if lang in _JVM_LANGS:
            pkg, _ = _extract_jvm_package_and_imports(tree, data, lang)
            stem = os.path.splitext(os.path.basename(fe.rel_path))[0]
            if pkg:
                jvm_by_fqn[f"{pkg}.{stem}"] = fe.rel_path
                jvm_by_pkg.setdefault(pkg, []).append(fe.rel_path)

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
            for spec, names in _extract_ts_js_imports_from_tree(tree, data):
                tgt = _resolve_ts_js_specifier(rel_path, spec, file_set)
                if tgt:
                    add_edge(rel_path, tgt, names)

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
                        continue
                for tgt in go_by_dir.get(rel_dir, ()):
                    add_edge(rel_path, tgt, [alias])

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

    return edges, import_name_map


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


# ---------------------------------------------------------------------------
# Call-Edge Extraction
# ---------------------------------------------------------------------------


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


#: Declarations that bind a name to a written type: fields, parameters and typed locals.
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
    file_import_names: dict[str, str],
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
        # 1. Bare call of an explicitly imported symbol (`import { recordEntry } from './ledger'`)
        #    or a Java/Kotlin static import (`import static x.RepositoryUtils.toContainsLike`)
        if not obj_name and callee_name in file_import_names:
            tgt_file = file_import_names[callee_name]
            hit = index.functions.get(tgt_file, {}).get(callee_name)
            hit = hit or _unique(index.methods_by_name.get(tgt_file, {}).get(callee_name, []))
            if hit:
                return hit
        # 2. Call qualified by an imported module, package or class (`ledger.recordEntry`,
        #    `cli.CLIError`, `Foo.bar` after `import x.Foo`)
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
