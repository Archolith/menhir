"""Polyglot symbol extraction.

Part of menhir.infrastructure.polyglot_treesitter; re-exported by that facade.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from menhir.infrastructure.polyglot_treesitter_js_syntax import js_definitions
from menhir.infrastructure.project_scanner_core import SymbolEntry, _read_text_for_scan
from menhir.infrastructure.polyglot_treesitter_core import (
    _MAX_SYMBOLS_PER_FILE, _TS_JS_LANGS, _C_CPP_LANGS, _parse_tree, _node_text, _signature, _child_text_by_field, _first_child_of_types,
)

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
                signature=_signature(node, data),
                docstring="",
                parent=parent,
            )
        )
        return True

    if lang in _TS_JS_LANGS:
        for found in js_definitions(tree.root_node, data):
            if not add_sym(found.name, found.kind, found.node, found.parent):
                break
        return symbols, truncated

    def enter(node: Any, class_ctx: str) -> list[tuple[Any, str]]:
        """Store what *node* declares; the nodes to look at next, each with its class."""
        nt = node.type
        nested: list[tuple[Any, str]] = []

        if lang == "kotlin":
            if nt in ("class_declaration", "object_declaration", "interface_declaration"):
                ident = _first_child_of_types(node, ("type_identifier", "simple_identifier"))
                name = _node_text(ident, data).strip() if ident is not None else ""
                if add_sym(name, "class", node, parent=class_ctx):
                    nested = [(ch, name or class_ctx) for ch in node.children]
                return nested
            if nt == "function_declaration":
                ident = _first_child_of_types(node, ("simple_identifier",))
                name = _node_text(ident, data).strip() if ident is not None else ""
                add_sym(name, "method" if class_ctx else "function", node, parent=class_ctx)
                return nested

        elif lang == "java":
            if nt in ("class_declaration", "interface_declaration", "enum_declaration", "record_declaration"):
                name = _child_text_by_field(node, "name", data)
                if add_sym(name, "class", node, parent=class_ctx):
                    nested = [(ch, name or class_ctx) for ch in node.children]
                return nested
            if nt in ("method_declaration", "constructor_declaration", "compact_constructor_declaration"):
                name = _child_text_by_field(node, "name", data)
                add_sym(name, "method", node, parent=class_ctx)
                return nested

        elif lang == "go":
            if nt == "type_spec":
                name = _child_text_by_field(node, "name", data)
                add_sym(name, "class", node)
                declared = node.child_by_field_name("type")
                if declared is not None and declared.type == "interface_type":
                    for ch in declared.children:
                        if ch.type in ("method_elem", "method_spec"):  # the name depends on the grammar's version
                            add_sym(_child_text_by_field(ch, "name", data), "method", ch, parent=name)
                return nested
            if nt == "function_declaration":
                name = _child_text_by_field(node, "name", data)
                add_sym(name, "function", node)
                return nested
            if nt == "method_declaration":
                name = _child_text_by_field(node, "name", data)
                recv = node.child_by_field_name("receiver")
                parent = _extract_go_receiver_type(recv, data) if recv is not None else ""
                add_sym(name, "method", node, parent=parent)
                return nested

        elif lang == "rust":
            if nt in ("struct_item", "enum_item", "trait_item"):
                name = _child_text_by_field(node, "name", data)
                add_sym(name, "class", node)
                if nt == "trait_item":
                    nested = [(ch, name) for ch in node.children]
                return nested
            if nt == "impl_item":
                t_node = node.child_by_field_name("type")
                impl_type = _extract_rust_type_name(t_node, data) if t_node is not None else ""
                nested = [(ch, impl_type or class_ctx) for ch in node.children]
                return nested
            if nt == "function_item" or (nt == "function_signature_item" and class_ctx):
                name = _child_text_by_field(node, "name", data)
                add_sym(name, "method" if class_ctx else "function", node, parent=class_ctx)
                return nested

        elif lang in _C_CPP_LANGS:
            if nt in ("struct_specifier", "union_specifier", "enum_specifier", "class_specifier"):
                if node.child_by_field_name("body") is not None:
                    name = _child_text_by_field(node, "name", data)
                    if add_sym(name, "class", node, parent=class_ctx):
                        if lang == "cpp":
                            nested = [(ch, name or class_ctx) for ch in node.children]
                    return nested
            if nt == "function_definition":
                decl = node.child_by_field_name("declarator")
                fn_name, qual_cls = _extract_c_declarator_name(decl, data)
                parent = qual_cls or class_ctx
                add_sym(fn_name, "method" if parent else "function", node, parent=parent)
                return nested

        return [(ch, class_ctx) for ch in node.children]

    stack: list[tuple[Any, str]] = [(tree.root_node, "")]
    while stack and not truncated:
        stack.extend(reversed(enter(*stack.pop())))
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


def _read_go_module_path(root: Path) -> str:
    gomod = root / "go.mod"
    if not gomod.is_file():
        return ""
    try:
        # Through the scan reader: a go.mod the scan did not select is refused as absent (F-8).
        for line in _read_text_for_scan(gomod).splitlines():
            m = re.match(r"^\s*module\s+(\S+)", line)
            if m:
                return m.group(1).strip()
    except OSError:
        return ""
    return ""
