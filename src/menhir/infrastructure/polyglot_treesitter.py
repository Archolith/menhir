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

# Compatibility re-exports: existing callers and tests import these names
# (including privates) from menhir.infrastructure.polyglot_treesitter.
from menhir.infrastructure.polyglot_treesitter_core import (
    logger, _MAX_SYMBOLS_PER_FILE, EXT_TO_LANG, _TS_JS_LANGS, _JVM_LANGS, _C_CPP_LANGS, _SELF_RECEIVERS, _IMPLICIT_THIS_LANGS, _MINIFIED_SUFFIXES, _MINIFIED_MIN_CHARS, _MINIFIED_MEAN_LINE, _PARSERS, _TS_AVAILABLE, is_treesitter_available, lang_for_path, _get_parser, _looks_minified, _parse_tree, _node_text, _first_line, _child_text_by_field, _first_child_of_types, _sym_path,
)
from menhir.infrastructure.polyglot_treesitter_symbols import (
    extract_polyglot_symbols, _extract_c_declarator_name, _extract_go_receiver_name, _extract_go_receiver_type, _extract_rust_type_name, _read_go_module_path,
)
from menhir.infrastructure.polyglot_treesitter_imports import (
    _extract_jvm_package_and_imports, _extract_go_imports, extract_polyglot_imports, _extract_c_includes, _resolve_c_include,
    PolyglotImports, read_polyglot_imports,
)
from menhir.infrastructure.polyglot_treesitter_bindings import (
    FileImports, ImportTarget,
)
from menhir.infrastructure.polyglot_treesitter_js import JsModules, JsRef
from menhir.infrastructure.polyglot_treesitter_js_calls import extract_js_call_edges
from menhir.infrastructure.polyglot_treesitter_resolve import (
    _DECL_NODE_TYPES, _TYPE_NAME, _TYPE_QUALIFIERS, PolyglotSymbolIndex, build_symbol_index, _unique, _type_name, _decl_name,
)
from menhir.infrastructure.polyglot_treesitter_call_resolve import (
    extract_polyglot_call_edges as _extract_non_rust_call_edges,
)
from menhir.infrastructure.polyglot_treesitter_rust_calls import (
    extract_rust_call_edges,
)


def extract_polyglot_call_edges(
    text: str,
    rel_path: str,
    lang: str,
    file_imports: FileImports | None,
    tl_lookup: dict[tuple[str, str], str],
    method_lookup: dict[tuple[str, str, str], str],
    js_modules: JsModules,
    imported_files: set[str] | None = None,
    symbol_index: PolyglotSymbolIndex | None = None,
) -> list[CallEdge]:
    """Extract one file's intra-project CallEdges under its language's scoping rules."""
    if lang == "rust":
        return extract_rust_call_edges(
            text, rel_path, file_imports, tl_lookup, method_lookup,
            imported_files=imported_files, symbol_index=symbol_index,
        )
    if lang in _TS_JS_LANGS:
        return extract_js_call_edges(
            text, rel_path, lang, js_modules, symbol_index or build_symbol_index(tl_lookup, method_lookup),
        )
    return _extract_non_rust_call_edges(
        text, rel_path, lang, file_imports, tl_lookup, method_lookup,
        imported_files=imported_files, symbol_index=symbol_index,
    )


__all__ = [
    'logger',
    '_MAX_SYMBOLS_PER_FILE',
    'EXT_TO_LANG',
    '_TS_JS_LANGS',
    '_JVM_LANGS',
    '_C_CPP_LANGS',
    '_SELF_RECEIVERS',
    '_IMPLICIT_THIS_LANGS',
    '_MINIFIED_SUFFIXES',
    '_MINIFIED_MIN_CHARS',
    '_MINIFIED_MEAN_LINE',
    '_PARSERS',
    '_TS_AVAILABLE',
    'is_treesitter_available',
    'lang_for_path',
    '_get_parser',
    '_looks_minified',
    '_parse_tree',
    '_node_text',
    '_first_line',
    '_child_text_by_field',
    '_first_child_of_types',
    '_sym_path',
    'extract_polyglot_symbols',
    '_extract_c_declarator_name',
    '_extract_go_receiver_name',
    '_extract_go_receiver_type',
    '_extract_rust_type_name',
    '_read_go_module_path',
    '_extract_jvm_package_and_imports',
    '_extract_go_imports',
    'extract_polyglot_imports',
    'read_polyglot_imports',
    'PolyglotImports',
    'JsModules',
    'JsRef',
    '_extract_c_includes',
    '_resolve_c_include',
    'PolyglotSymbolIndex',
    'build_symbol_index',
    '_unique',
    '_DECL_NODE_TYPES',
    '_TYPE_NAME',
    '_TYPE_QUALIFIERS',
    '_type_name',
    '_decl_name',
    'extract_polyglot_call_edges',
    'FileImports',
    'ImportTarget',
    'annotations',
    'logging',
    'os',
    're',
    'dataclass',
    'Path',
    'Any',
    'Callable',
    'CallEdge',
    'FileEntry',
    'ImportEdge',
    'SymbolEntry',
]
