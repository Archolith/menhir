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
    _resolve_ts_js_specifier, _extract_ts_js_imports_from_tree, _collect_ts_import_names, _extract_jvm_package_and_imports, _extract_go_imports, _extract_rust_uses, extract_polyglot_imports, _extract_c_includes, _resolve_c_include,
)
from menhir.infrastructure.polyglot_treesitter_resolve import (
    _DECL_NODE_TYPES, _TYPE_NAME, _TYPE_QUALIFIERS, _resolve_rust_use, PolyglotSymbolIndex, build_symbol_index, _unique, _type_name, _decl_name, _declared_types, extract_polyglot_call_edges,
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
    '_resolve_ts_js_specifier',
    '_extract_ts_js_imports_from_tree',
    '_collect_ts_import_names',
    '_extract_jvm_package_and_imports',
    '_extract_go_imports',
    '_extract_rust_uses',
    'extract_polyglot_imports',
    '_extract_c_includes',
    '_resolve_c_include',
    '_resolve_rust_use',
    'PolyglotSymbolIndex',
    'build_symbol_index',
    '_unique',
    '_DECL_NODE_TYPES',
    '_TYPE_NAME',
    '_TYPE_QUALIFIERS',
    '_type_name',
    '_decl_name',
    '_declared_types',
    'extract_polyglot_call_edges',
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
