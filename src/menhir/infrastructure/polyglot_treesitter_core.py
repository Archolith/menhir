"""Language tables, parser cache, and tree helpers for the polyglot modules.

Part of menhir.infrastructure.polyglot_treesitter; re-exported by that facade.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any
from menhir.infrastructure.project_scanner_core import SymbolEntry

if TYPE_CHECKING:
    from tree_sitter import Node

logger = logging.getLogger("menhir.infrastructure.polyglot_treesitter")


#: The same as for a Python file (`_SYMBOL_PER_FILE_CAP`).
_MAX_SYMBOLS_PER_FILE = 200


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


_SELF_RECEIVERS = frozenset({"this", "self", "Self"})


_IMPLICIT_THIS_LANGS = frozenset({"java", "kotlin", "c", "cpp"})


_MINIFIED_SUFFIXES = (".min.js", ".min.mjs", ".min.cjs", ".bundle.js")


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


_IMPORT_GAP_LANG_NAMES = {
    "java": "Java",
    "kotlin": "Kotlin",
    "go": "Go",
    "c": "C",
    "cpp": "C++",
    "rust": "Rust",
}


def _file_kind(rel_path: str) -> str:
    """How to name *rel_path*'s kind of file in a gap clause, e.g. '.cs files'."""
    low = rel_path.lower()
    for suffix in _MINIFIED_SUFFIXES:
        if low.endswith(suffix):
            return f"{suffix} files"
    ext = os.path.splitext(rel_path)[1].lower()
    return f"{ext} files" if ext else "files with no extension"


def import_link_gap(rel_path: str) -> str:
    """Why *rel_path* has no import links, as a clause, or "" when Menhir reads them."""
    if rel_path in ("", "."):
        return ""
    if rel_path.lower().endswith(_MINIFIED_SUFFIXES):
        return f"Menhir does not read import links for {_file_kind(rel_path)}"
    ext = os.path.splitext(rel_path)[1].lower()
    if ext == ".py":
        return ""
    lang = EXT_TO_LANG.get(ext)
    if lang in _TS_JS_LANGS:
        return ""
    if lang in _IMPORT_GAP_LANG_NAMES:
        return (
            f"{_IMPORT_GAP_LANG_NAMES[lang]} files can use each other without an import, "
            "and Menhir can miss those links"
        )
    return f"Menhir does not read import links for {_file_kind(rel_path)}"


def symbol_read_gap(rel_path: str) -> str:
    """Why Menhir reads no symbols from *rel_path*, as a clause, or "" when it does."""
    if rel_path in ("", "."):
        return ""
    if os.path.splitext(rel_path)[1].lower() == ".py":
        return ""
    if lang_for_path(rel_path) is not None:
        return ""
    return f"Menhir does not read symbols from {_file_kind(rel_path)}"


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


_BODY_NODE_TYPES = (
    "block", "statement_block", "function_body", "class_body", "enum_class_body",
    "field_declaration_list", "declaration_list", "enum_body", "interface_body",
    "compound_statement", "body",
)


def _body_node(node: Node) -> Node | None:
    """Return the declaration's body node, looking through a declarator's value."""
    for _ in range(3):
        body = node.child_by_field_name("body")
        if body is None:
            body = _first_child_of_types(node, _BODY_NODE_TYPES)
        if body is not None:
            return body
        value = node.child_by_field_name("value")
        if value is None:
            return None
        node = value
    return None


def _signature(node: Node, data: bytes) -> str:
    """Source text from the declaration start up to the start of its body.

    Uses the parsed node's byte offsets, so a ``{`` inside a default argument cannot cut it
    early. Whitespace runs collapse to one space. A declaration with no body node keeps the
    first-line rule, which sends no later line.
    """
    body = _body_node(node)
    if body is None or body.start_byte <= node.start_byte or body.start_byte > node.end_byte:
        return _first_line(node, data)
    raw = data[node.start_byte : body.start_byte].decode("utf-8", errors="replace")
    return " ".join(raw.split())[:160]


def _walk_nodes(root: Node, enter: Callable[[Node], Iterable[Node]]) -> None:
    """Visit *root* and the nodes *enter* returns for it, depth first and in order.

    Generated tables and long macro bodies nest thousands of levels deep, past Python's recursion
    limit, so nothing that walks a whole file may recurse.
    """
    stack = [root]
    while stack:
        stack.extend(reversed(list(enter(stack.pop()))))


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
