"""Rust name binding, module paths, and call-edge resolution.

Part of menhir.infrastructure.polyglot_treesitter; the facade and import binding
delegate Rust work here.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from menhir.infrastructure.polyglot_treesitter_bindings import FileImports, ImportTarget
from menhir.infrastructure.polyglot_treesitter_call_resolve import (
    _CallEdgeWalker,
    _CallResolver,
)
from menhir.infrastructure.polyglot_treesitter_core import (
    _SELF_RECEIVERS,
    _parse_tree,
)
from menhir.infrastructure.polyglot_treesitter_resolve import (
    PolyglotSymbolIndex,
    build_symbol_index,
)
from menhir.infrastructure.polyglot_treesitter_scope import (
    Binding,
    Frames,
    declared_bindings,
    file_variable_types,
    lookup,
    make_binding,
    opens_scope,
    resets_scope,
)
from menhir.infrastructure.polyglot_treesitter_symbols import _extract_rust_type_name
from menhir.infrastructure.project_scanner_core import CallEdge

if TYPE_CHECKING:
    from tree_sitter import Node, Tree

_CRATE_ROOT_DIRS = frozenset({"tests", "examples", "benches", "bin"})
_USE_LEAF_NODE_TYPES = frozenset({
    "identifier", "scoped_identifier", "use_as_clause", "self", "super", "crate",
    "use_wildcard", "scoped_use_list", "use_list",
})
_PATH_NODE_TYPES = frozenset({
    "identifier", "scoped_identifier", "self", "super", "crate",
})
_ITEM_CONTAINER_NODE_TYPES = frozenset({"source_file", "declaration_list", "block"})


@dataclass(frozen=True)
class _UseLeaf:
    """One resolved leaf of a Rust `use` tree."""

    segments: tuple[str, ...]
    local: str
    is_glob: bool = False


@dataclass(frozen=True)
class _ResolvedPath:
    """The module file a path names and the item segments left inside it."""

    file: str
    items: tuple[str, ...]


@dataclass(frozen=True)
class _InlineSuperTask:
    """`use super::X` in an inline module: bind X from the enclosing module later."""

    scope: tuple[str, ...]
    parent_scope: tuple[str, ...]
    local: str
    name: str


def _text(node: Node, data: bytes) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _child_text(node: Node, field: str, data: bytes) -> str:
    child = node.child_by_field_name(field)
    return _text(child, data).strip() if child is not None else ""


def _clean_name(raw: str) -> str:
    text = raw.strip()
    return text[2:] if text.startswith("r#") else text


def _is_scope_node(node: Node) -> bool:
    if node.type == "block":
        return True
    return (
        node.type == "declaration_list"
        and node.parent is not None
        and node.parent.type == "mod_item"
    )


def _scope_id(node: Node) -> str:
    return f"{node.type}:{node.start_byte}"


def _is_mod_scope_id(element: str) -> bool:
    return element.startswith("declaration_list:")


def rust_scope_at(node: Node) -> tuple[str, ...]:
    """The enclosing module bodies and blocks, innermost last."""
    parts: list[str] = []
    cur = node.parent
    while cur is not None:
        if _is_scope_node(cur):
            parts.append(_scope_id(cur))
        cur = cur.parent
    parts.reverse()
    return tuple(parts)


def _inline_module_names(node: Node, data: bytes) -> tuple[str, ...]:
    """The names of the inline `mod x { ... }` bodies enclosing *node*."""
    names: list[str] = []
    cur = node.parent
    while cur is not None:
        if cur.type == "mod_item":
            body = cur.child_by_field_name("body")
            name = cur.child_by_field_name("name")
            if (
                body is not None
                and name is not None
                and body.start_byte <= node.start_byte < body.end_byte
            ):
                names.append(_clean_name(_text(name, data)))
        cur = cur.parent
    names.reverse()
    return tuple(names)


def _item_container(node: Node) -> Node | None:
    """The node whose direct children are the items of *node*'s module scope."""
    cur = node.parent
    while cur is not None:
        if cur.type in _ITEM_CONTAINER_NODE_TYPES:
            return cur
        cur = cur.parent
    return None


def _child_module_names(node: Node, data: bytes) -> set[str]:
    """Names of the `mod X;` / `mod X {}` items declared beside *node*."""
    container = _item_container(node)
    if container is None:
        return set()
    names: set[str] = set()
    for child in container.children:
        if child.type != "mod_item":
            continue
        name_node = child.child_by_field_name("name")
        if name_node is not None:
            names.add(_clean_name(_text(name_node, data)))
    return names


def _self_rooted_leaf(leaf: _UseLeaf, child_modules: set[str]) -> _UseLeaf:
    """Rust 2018 uniform paths: a leading child module name means `self::`."""
    if not leaf.segments or leaf.segments[0] in ("crate", "self", "super"):
        return leaf
    if leaf.segments[0] not in child_modules:
        return leaf
    return _UseLeaf(("self",) + leaf.segments, leaf.local, leaf.is_glob)


def _parent_module_scope(scope: tuple[str, ...]) -> tuple[str, ...]:
    for index in range(len(scope) - 1, -1, -1):
        if _is_mod_scope_id(scope[index]):
            return scope[:index]
    return ()


def _path_segments(node: Node, data: bytes) -> list[str]:
    if node.type == "scoped_identifier":
        path = node.child_by_field_name("path")
        name = node.child_by_field_name("name")
        out = _path_segments(path, data) if path is not None else []
        if name is not None:
            out.extend(_path_segments(name, data))
        return out
    if node.type in ("identifier", "type_identifier", "self", "super", "crate"):
        return [_clean_name(_text(node, data))]
    return [
        _clean_name(segment)
        for segment in _text(node, data).strip().split("::")
        if segment.strip() and segment.strip() != "*"
    ]


def _use_leaf_for_path(
    path: Node, prefix: tuple[str, ...], alias: str, data: bytes
) -> _UseLeaf | None:
    if path.type == "self":
        if not prefix:
            return None
        return _UseLeaf(prefix, alias or prefix[-1], False)
    segments = prefix + tuple(_path_segments(path, data))
    if not segments:
        return None
    return _UseLeaf(segments, alias or segments[-1], False)


def _wildcard_path_segments(node: Node, data: bytes) -> tuple[str, ...]:
    for child in node.children:
        if child.type in _PATH_NODE_TYPES:
            return tuple(_path_segments(child, data))
    raw = _text(node, data).strip()
    if raw.endswith("::*"):
        raw = raw[:-3]
    elif raw == "*":
        return ()
    return tuple(
        _clean_name(part)
        for part in raw.split("::")
        if part.strip() and part.strip() != "*"
    )


def _use_leaves(node: Node, prefix: tuple[str, ...], data: bytes) -> list[_UseLeaf]:
    node_type = node.type
    if node_type == "scoped_use_list":
        path = node.child_by_field_name("path")
        base = prefix + tuple(_path_segments(path, data)) if path is not None else prefix
        list_node = node.child_by_field_name("list")
        return _use_list_leaves(list_node, base, data) if list_node is not None else []
    if node_type == "use_list":
        return _use_list_leaves(node, prefix, data)
    if node_type == "use_as_clause":
        path = node.child_by_field_name("path")
        alias_node = node.child_by_field_name("alias")
        alias = _clean_name(_text(alias_node, data)) if alias_node is not None else ""
        if path is None:
            return []
        leaf = _use_leaf_for_path(path, prefix, alias, data)
        return [leaf] if leaf is not None else []
    if node_type == "use_wildcard":
        segments = prefix + _wildcard_path_segments(node, data)
        return [_UseLeaf(segments, "", True)] if segments else []
    if node_type in ("identifier", "self", "super", "crate", "scoped_identifier"):
        leaf = _use_leaf_for_path(node, prefix, "", data)
        return [leaf] if leaf is not None else []
    return []


def _use_list_leaves(
    list_node: Node, prefix: tuple[str, ...], data: bytes
) -> list[_UseLeaf]:
    leaves: list[_UseLeaf] = []
    for child in list_node.children:
        if child.type in _USE_LEAF_NODE_TYPES:
            leaves.extend(_use_leaves(child, prefix, data))
    return leaves


def _rust_use_leaves(argument: Node | None, data: bytes) -> list[_UseLeaf]:
    return _use_leaves(argument, (), data) if argument is not None else []


def _dir_parts(rel_path: str) -> tuple[str, ...]:
    parent = os.path.dirname(rel_path)
    return tuple(parent.split("/")) if parent else ()


def _is_loose_crate_child(rel_path: str, file_set: frozenset[str] | set[str]) -> bool:
    parts = _dir_parts(rel_path)
    if not parts or parts[-1] not in _CRATE_ROOT_DIRS:
        return False
    if os.path.basename(rel_path) == "mod.rs":
        return False
    parent_dir = "/".join(parts[:-1])
    parent_name = parts[-1]
    parent_file = f"{parent_dir}/{parent_name}.rs" if parent_dir else f"{parent_name}.rs"
    parent_mod = (
        f"{parent_dir}/{parent_name}/mod.rs" if parent_dir else f"{parent_name}/mod.rs"
    )
    return parent_file not in file_set and parent_mod not in file_set


def _is_crate_root_build(rel_path: str, file_set: frozenset[str] | set[str]) -> bool:
    if os.path.basename(rel_path) != "build.rs":
        return False
    parent = os.path.dirname(rel_path)
    if not parent:
        return True
    return f"{parent}/Cargo.toml" in file_set


def rust_crate_root_parts(
    rel_path: str, file_set: frozenset[str] | set[str]
) -> tuple[str, ...]:
    """The directory segments of the crate root owning *rel_path*."""
    parts = _dir_parts(rel_path)
    base = os.path.basename(rel_path)
    if base in ("lib.rs", "main.rs"):
        return parts
    for cut in range(len(parts), -1, -1):
        prefix = parts[:cut]
        joined = "/".join(prefix)
        for name in ("lib.rs", "main.rs"):
            candidate = f"{joined}/{name}" if joined else name
            if candidate in file_set and candidate != rel_path:
                return prefix
    if _is_crate_root_build(rel_path, file_set):
        return parts
    if _is_loose_crate_child(rel_path, file_set):
        return parts
    if "src" in parts:
        index = len(parts) - 1 - parts[::-1].index("src")
        return parts[: index + 1]
    return ()


def rust_module_parts(
    rel_path: str, file_set: frozenset[str] | set[str]
) -> tuple[str, ...]:
    """The module path segments a Rust file itself names."""
    parts = _dir_parts(rel_path)
    base = os.path.basename(rel_path)
    if base in ("lib.rs", "main.rs", "mod.rs"):
        return parts
    if _is_crate_root_build(rel_path, file_set):
        return parts
    if _is_loose_crate_child(rel_path, file_set):
        return parts
    return parts + (base[:-3] if base.endswith(".rs") else base,)


def _find_module_file(
    parts: tuple[str, ...],
    crate_root: tuple[str, ...],
    file_set: frozenset[str] | set[str],
    importer: str,
) -> str:
    if not parts:
        for candidate in ("lib.rs", "main.rs"):
            if candidate in file_set:
                return candidate
        return ""
    joined = "/".join(parts)
    if parts == crate_root:
        candidates = (
            f"{joined}/lib.rs", f"{joined}/main.rs",
            f"{joined}.rs", f"{joined}/mod.rs",
        )
    else:
        candidates = (f"{joined}.rs", f"{joined}/mod.rs")
    if importer in candidates and importer in file_set:
        return importer
    for candidate in candidates:
        if candidate in file_set:
            return candidate
    return ""


def _split_rust_base(
    segments: tuple[str, ...],
    current_module: tuple[str, ...],
    crate_root: tuple[str, ...],
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    first = segments[0]
    if first == "crate":
        return crate_root, segments[1:]
    if first not in ("self", "super"):
        return None
    base = list(current_module)
    rest = list(segments[1:])
    climbs = 1 if first == "super" else 0
    while rest and rest[0] == "super":
        climbs += 1
        rest.pop(0)
    if climbs > len(base) - len(crate_root):
        return None
    if climbs:
        base = base[: len(base) - climbs]
    return tuple(base), tuple(rest)


def _resolve_from_base(
    base: tuple[str, ...],
    rest: tuple[str, ...],
    crate_root: tuple[str, ...],
    file_set: frozenset[str] | set[str],
    importer: str,
) -> _ResolvedPath | None:
    for cut in range(len(rest), 0, -1):
        found = _find_module_file(base + rest[:cut], crate_root, file_set, importer)
        if found:
            return _ResolvedPath(found, rest[cut:])
    found = _find_module_file(base, crate_root, file_set, importer)
    if found:
        return _ResolvedPath(found, rest)
    return None


def _resolve_path_segments(
    rel_path: str,
    file_set: frozenset[str] | set[str],
    segments: tuple[str, ...],
    current_module: tuple[str, ...],
    crate_root: tuple[str, ...],
) -> _ResolvedPath | None:
    if not segments:
        return None
    split = _split_rust_base(segments, current_module, crate_root)
    if split is None:
        return None
    base, rest = split
    return _resolve_from_base(base, rest, crate_root, file_set, rel_path)


def _resolve_from_module_target(
    target_file: str,
    rest: tuple[str, ...],
    crate_root: tuple[str, ...],
    file_set: frozenset[str] | set[str],
    importer: str,
) -> _ResolvedPath:
    if not rest:
        return _ResolvedPath(target_file, ())
    base = rust_module_parts(target_file, file_set)
    for cut in range(len(rest), 0, -1):
        found = _find_module_file(base + rest[:cut], crate_root, file_set, importer)
        if found:
            return _ResolvedPath(found, rest[cut:])
    return _ResolvedPath(target_file, rest)


def _import_target(module_file: str, items: tuple[str, ...]) -> ImportTarget:
    if not items:
        return ImportTarget(module_file, "")
    if len(items) == 1:
        return ImportTarget(module_file, items[0])
    return ImportTarget(module_file, items[-1], owner="::".join(items[:-1]))


def _visible_scopes(
    file_imports: FileImports, scope: tuple[str, ...]
) -> list[tuple[str, ...]]:
    result: list[tuple[str, ...]] = []
    allow_parent = False
    for index in range(len(scope), -1, -1):
        prefix = scope[:index]
        result.append(prefix)
        if file_imports.parent_is_visible(prefix):
            allow_parent = True
        if index > 0 and _is_mod_scope_id(scope[index - 1]):
            if not allow_parent:
                break
            allow_parent = False
    return result


def _lookup_targets(
    file_imports: FileImports, scope: tuple[str, ...], name: str
) -> set[ImportTarget]:
    for visible in _visible_scopes(file_imports, scope):
        targets = file_imports.targets(visible, name)
        if targets:
            return set(targets)
    return set()


def _visible_open_files(
    file_imports: FileImports, scope: tuple[str, ...]
) -> set[str]:
    files: set[str] = set()
    for visible in _visible_scopes(file_imports, scope):
        files.update(file_imports.open_in(visible))
    return files


def _bind_inline_super_task(
    rel_path: str,
    task: _InlineSuperTask,
    bound: FileImports,
) -> None:
    targets = _lookup_targets(bound, task.parent_scope, task.name) if task.name else set()
    if targets:
        for target in targets:
            bound.bind(task.scope, task.local, target)
        return
    parent_open = _visible_open_files(bound, task.parent_scope)
    if parent_open:
        for file in parent_open:
            bound.open_file(task.scope, file)
        return
    if task.name:
        bound.bind(task.scope, task.local, ImportTarget(rel_path, task.name))


def _module_scope_at_depth(
    scope: tuple[str, ...], depth: int
) -> tuple[str, ...]:
    """The module-body scope tuple of the inline module at *depth* (0 = file root)."""
    if depth <= 0:
        return ()
    seen = 0
    for index, element in enumerate(scope):
        if _is_mod_scope_id(element):
            seen += 1
            if seen == depth:
                return scope[: index + 1]
    return ()


def _leading_super_count(segments: tuple[str, ...]) -> int:
    count = 0
    for segment in segments:
        if segment == "super":
            count += 1
        elif segment == "self" and count == 0:
            continue
        else:
            break
    return count


def _bind_unresolved_inline_super(
    rel_path: str,
    leaf: _UseLeaf,
    scope: tuple[str, ...],
    inline_names: tuple[str, ...],
    bound: FileImports,
    pending: list[_InlineSuperTask],
) -> None:
    """An inline `super` path naming a parent inline module rather than a file."""
    if not inline_names or not leaf.segments or leaf.segments[0] != "super":
        return
    climbs = _leading_super_count(leaf.segments)
    target_depth = len(inline_names) - climbs
    if target_depth < 0:
        return
    target_scope = _module_scope_at_depth(scope, target_depth)
    if leaf.is_glob:
        if climbs == len(leaf.segments):
            bound.expose_parent(scope)
        return
    name = leaf.segments[climbs] if climbs < len(leaf.segments) else ""
    pending.append(_InlineSuperTask(scope, target_scope, leaf.local, name))


def _bind_own_module_leaf(
    rel_path: str,
    leaf: _UseLeaf,
    items: tuple[str, ...],
    scope: tuple[str, ...],
    inline_names: tuple[str, ...],
    bound: FileImports,
    pending: list[_InlineSuperTask],
) -> None:
    if inline_names and leaf.segments and leaf.segments[0] == "super":
        pending.append(_InlineSuperTask(
            scope, _parent_module_scope(scope), leaf.local,
            items[0] if items else "",
        ))
        return
    if items and leaf.local:
        bound.bind(scope, leaf.local, _import_target(rel_path, items))


def _apply_glob_leaf(
    rel_path: str,
    leaf: _UseLeaf,
    resolved: _ResolvedPath,
    scope: tuple[str, ...],
    inline_names: tuple[str, ...],
    add_edge: Callable[[str, str], None],
    bound: FileImports,
) -> None:
    if resolved.items:
        return
    if resolved.file == rel_path:
        if inline_names and leaf.segments and leaf.segments[0] == "super":
            bound.expose_parent(scope)
        return
    add_edge(rel_path, resolved.file)
    bound.open_file(scope, resolved.file)


def _apply_leaf(
    rel_path: str,
    leaf: _UseLeaf,
    resolved: _ResolvedPath,
    scope: tuple[str, ...],
    inline_names: tuple[str, ...],
    add_edge: Callable[[str, str], None],
    bound: FileImports,
    pending: list[_InlineSuperTask],
) -> None:
    if leaf.is_glob:
        _apply_glob_leaf(
            rel_path, leaf, resolved, scope, inline_names, add_edge, bound
        )
        return
    if resolved.file == rel_path:
        _bind_own_module_leaf(
            rel_path, leaf, resolved.items, scope, inline_names, bound, pending
        )
        return
    add_edge(rel_path, resolved.file)
    if leaf.local:
        bound.bind(scope, leaf.local, _import_target(resolved.file, resolved.items))


def _bind_module_declaration(
    rel_path: str,
    node: Node,
    data: bytes,
    file_set: frozenset[str] | set[str],
    add_edge: Callable[[str, str], None],
    bound: FileImports,
    crate_root: tuple[str, ...],
    file_module: tuple[str, ...],
) -> None:
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return
    name = _clean_name(_text(name_node, data))
    if not name:
        return
    inline_names = _inline_module_names(node, data)
    parts = file_module + inline_names + (name,)
    target = _find_module_file(parts, crate_root, file_set, rel_path)
    if not target or target == rel_path:
        return
    scope = rust_scope_at(node)
    add_edge(rel_path, target)
    bound.bind(scope, name, ImportTarget(target, ""))


def _bind_use_node(
    rel_path: str,
    node: Node,
    data: bytes,
    file_set: frozenset[str] | set[str],
    add_edge: Callable[[str, str], None],
    bound: FileImports,
    crate_root: tuple[str, ...],
    file_module: tuple[str, ...],
    pending: list[_InlineSuperTask],
) -> None:
    scope = rust_scope_at(node)
    inline_names = _inline_module_names(node, data)
    current_module = file_module + inline_names
    argument = node.child_by_field_name("argument")
    child_modules = _child_module_names(node, data)
    for leaf in _rust_use_leaves(argument, data):
        leaf = _self_rooted_leaf(leaf, child_modules)
        resolved = _resolve_path_segments(
            rel_path, file_set, leaf.segments, current_module, crate_root
        )
        if resolved is None and leaf.segments[0] not in ("crate", "self", "super"):
            if not leaf.is_glob:
                bound.bind_external(scope, leaf.local)
            continue
        if resolved is None:
            _bind_unresolved_inline_super(
                rel_path, leaf, scope, inline_names, bound, pending
            )
            continue
        _apply_leaf(
            rel_path, leaf, resolved, scope, inline_names,
            add_edge, bound, pending,
        )


def bind_rust_imports(
    rel_path: str,
    tree: Tree,
    data: bytes,
    file_set: frozenset[str] | set[str],
    add_edge: Callable[[str, str], None],
    bound: FileImports,
) -> None:
    """Bind one Rust file's uses and module declarations into *bound*."""
    crate_root = rust_crate_root_parts(rel_path, file_set)
    file_module = rust_module_parts(rel_path, file_set)
    pending: list[_InlineSuperTask] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type == "use_declaration":
            _bind_use_node(
                rel_path, node, data, file_set, add_edge, bound,
                crate_root, file_module, pending,
            )
            continue
        if node.type == "mod_item" and node.child_by_field_name("body") is None:
            _bind_module_declaration(
                rel_path, node, data, file_set, add_edge, bound,
                crate_root, file_module,
            )
        stack.extend(node.children)
    pending.sort(key=lambda task: len(task.scope))
    for task in pending:
        _bind_inline_super_task(rel_path, task, bound)


# --- call resolution ------------------------------------------------------------------------


def _index_file_set(index: PolyglotSymbolIndex) -> set[str]:
    return set(index.functions) | set(index.methods) | set(index.methods_by_name)


def _rust_call_target(node: Node, data: bytes) -> tuple[str, list[str], str]:
    fn_node = node.child_by_field_name("function")
    if fn_node is None and node.children:
        fn_node = node.children[0]
    if fn_node is None:
        return "", [], ""
    while fn_node is not None and fn_node.type == "generic_function":
        inner = fn_node.child_by_field_name("function")
        if inner is None:
            break
        fn_node = inner
    raw = _text(fn_node, data).strip()
    if fn_node.type == "field_expression":
        head, tail = raw.rsplit(".", 1) if "." in raw else ("", raw)
        chain = [_clean_name(part) for part in head.split(".") if part.strip()]
        return _clean_name(tail), chain, "."
    if "::" in raw:
        head, tail = raw.rsplit("::", 1)
        chain = [_clean_name(part) for part in head.split("::") if part.strip()]
        return _clean_name(tail), chain, "::"
    return _clean_name(raw), [], ""


class _RustCallResolver(_CallResolver):
    """Rust call resolution with module/block scopes and full paths."""

    def __init__(
        self,
        rel_path: str,
        file_imports: FileImports,
        index: PolyglotSymbolIndex,
        imported: tuple[str, ...],
        file_types: dict[str, str],
        file_set: set[str],
        root_functions: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__("rust", rel_path, file_imports, index, imported, file_types)
        self.root_functions = root_functions
        self.file_set = file_set
        self.crate_root = rust_crate_root_parts(rel_path, file_set)
        self.file_module = rust_module_parts(rel_path, file_set)

    def resolve_rust(
        self,
        callee: str,
        chain: list[str],
        separator: str,
        class_ctx: str,
        frames: Frames,
        own_fields: dict[str, Binding] | None,
        rust_scope: tuple[str, ...],
        inline_names: tuple[str, ...],
    ) -> str | None:
        if separator == ".":
            return self._field_call(
                callee, chain, class_ctx, frames, own_fields, rust_scope
            )
        if separator == "::" and chain:
            if chain == ["Self"]:
                return self._own_method(callee, class_ctx)
            if len(chain) > 1 or chain[0] in ("crate", "self", "super"):
                return self._path_call(callee, chain, rust_scope, inline_names)
            return self._qualified_bound_call(callee, chain[0], rust_scope)
        return self._bare_call(callee, frames, rust_scope)

    def _lookup_targets(
        self, rust_scope: tuple[str, ...], name: str
    ) -> set[ImportTarget]:
        return _lookup_targets(self.file_imports, rust_scope, name)

    def _type_methods_scoped(
        self, typ: str, callee: str, rust_scope: tuple[str, ...]
    ) -> str | None:
        paths: list[str] = []
        own = self.index.methods.get(self.rel_path, {}).get((typ, callee))
        if own:
            paths.append(own)
        for file in _visible_open_files(self.file_imports, rust_scope):
            hit = self.index.methods.get(file, {}).get((typ, callee))
            if hit:
                paths.append(hit)
        return self._exact(paths)

    def _method_of_type_scoped(
        self, typ: str, callee: str, rust_scope: tuple[str, ...]
    ) -> str | None:
        targets = self._lookup_targets(rust_scope, typ)
        if targets:
            return self._exact(self._typed_method(t, typ, callee) for t in targets)
        return self._type_methods_scoped(typ, callee, rust_scope)

    def _field_call(
        self,
        callee: str,
        chain: list[str],
        class_ctx: str,
        frames: Frames,
        own_fields: dict[str, Binding] | None,
        rust_scope: tuple[str, ...],
    ) -> str | None:
        last = chain[-1]
        if len(chain) == 1 and last in _SELF_RECEIVERS:
            return self._own_method(callee, class_ctx)
        if len(chain) == 2 and chain[0] in _SELF_RECEIVERS:
            field = own_fields.get(chain[1]) if own_fields else None
            if field is None or not field.type:
                return None
            return self._method_of_type_scoped(field.type, callee, rust_scope)
        if len(chain) > 1:
            binding = lookup(frames, last)
            typ = (binding.type if binding is not None else "") or (
                self.file_types.get(last) or last
            )
            return self._method_of_type_scoped(typ, callee, rust_scope)
        binding = lookup(frames, last)
        if binding is not None:
            return self._binding_method(binding, callee, rust_scope)
        typ = self.file_types.get(last)
        if typ:
            return self._method_of_type_scoped(typ, callee, rust_scope)
        targets = self._lookup_targets(rust_scope, last)
        if targets:
            return self._exact(self._qualified_target_symbol(t, callee) for t in targets)
        if last == class_ctx:
            return self._own_method(callee, class_ctx)
        return self._type_methods_scoped(last, callee, rust_scope)

    def _binding_method(
        self, binding: Binding, callee: str, rust_scope: tuple[str, ...]
    ) -> str | None:
        if binding.targets:
            return self._exact(
                self._qualified_target_symbol(t, callee) for t in binding.targets
            )
        if not binding.type:
            return None
        return self._method_of_type_scoped(binding.type, callee, rust_scope)

    def _qualified_target_symbol(self, target: ImportTarget, callee: str) -> str:
        if not target.name:
            return self.index.functions.get(target.file, {}).get(callee, "")
        return self.index.methods.get(target.file, {}).get((target.name, callee), "")

    def _qualified_bound_call(
        self, callee: str, qualifier: str, rust_scope: tuple[str, ...]
    ) -> str | None:
        targets = self._lookup_targets(rust_scope, qualifier)
        if targets:
            return self._exact(
                self._qualified_target_symbol(t, callee) for t in targets
            )
        return self._type_methods_scoped(qualifier, callee, rust_scope)

    def _bound_function(self, target: ImportTarget) -> str:
        if target.owner or not target.name:
            return ""
        return self.index.functions.get(target.file, {}).get(target.name, "")

    def _open_function_scoped(
        self, callee: str, rust_scope: tuple[str, ...]
    ) -> str | None:
        paths: list[str] = []
        for file in _visible_open_files(self.file_imports, rust_scope):
            if file == self.rel_path:
                continue
            hit = self.index.functions.get(file, {}).get(callee)
            if hit:
                paths.append(hit)
        return self._exact(paths)

    def _bare_call(
        self, callee: str, frames: Frames, rust_scope: tuple[str, ...]
    ) -> str | None:
        binding = lookup(frames, callee)
        if binding is not None:
            if binding.targets:
                return self._exact(self._bound_function(t) for t in binding.targets)
            return None
        own = self.index.functions.get(self.rel_path, {}).get(callee)
        targets = self._lookup_targets(rust_scope, callee)
        if targets:
            # Rust rejects a root `use` and a root `fn` naming the same value, so beside such a
            # function the binding is a module or type (`use std::process; fn process()`).
            if callee in self.root_functions and targets == self.file_imports.targets((), callee):
                return own
            return self._exact(self._bound_function(t) for t in targets)
        if own:
            return own
        return self._open_function_scoped(callee, rust_scope)

    def _resolve_chain(
        self,
        chain: list[str],
        rust_scope: tuple[str, ...],
        inline_names: tuple[str, ...],
    ) -> _ResolvedPath | None:
        current_module = self.file_module + inline_names
        first = chain[0]
        if first in ("crate", "self", "super"):
            return _resolve_path_segments(
                self.rel_path, self.file_set, tuple(chain),
                current_module, self.crate_root,
            )
        targets = self._lookup_targets(rust_scope, first)
        if targets:
            module_targets = [
                target for target in targets
                if not target.name and target.file
            ]
            if not module_targets:
                return None
            results = {
                _resolve_from_module_target(
                    target.file, tuple(chain[1:]), self.crate_root,
                    self.file_set, self.rel_path,
                )
                for target in module_targets
            }
            return next(iter(results)) if len(results) == 1 else None
        return _resolve_from_base(
            self.crate_root, tuple(chain), self.crate_root,
            self.file_set, self.rel_path,
        )

    def _path_call(
        self,
        callee: str,
        chain: list[str],
        rust_scope: tuple[str, ...],
        inline_names: tuple[str, ...],
    ) -> str | None:
        resolved = self._resolve_chain(chain, rust_scope, inline_names)
        if resolved is None:
            return None
        if not resolved.items:
            return self.index.functions.get(resolved.file, {}).get(callee)
        if len(resolved.items) == 1:
            return self.index.methods.get(resolved.file, {}).get(
                (resolved.items[0], callee)
            )
        return None


class _RustCallEdgeWalker(_CallEdgeWalker):
    """Walks one Rust file, recording call edges under the Rust scoping rules."""

    def __init__(
        self,
        data: bytes,
        rel_path: str,
        tl_lookup: dict[tuple[str, str], str],
        method_lookup: dict[tuple[str, str, str], str],
        resolver: _RustCallResolver,
    ) -> None:
        super().__init__("rust", data, rel_path, tl_lookup, method_lookup, resolver)
        self.rust_resolver = resolver

    def walk_rust(
        self,
        node: Node,
        caller_sym: str = "",
        class_ctx: str = "",
        rust_scope: tuple[str, ...] = (),
        frames: Frames = (),
        own_fields: dict[str, Binding] | None = None,
    ) -> None:
        enclosing = frames[-1] if frames else None
        frames = self._rust_child_frames(node, frames)
        rust_scope = self._rust_child_scope(node, rust_scope)
        class_ctx, own_fields = self._rust_owner_fields(node, class_ctx, own_fields)
        caller_sym = self._rust_caller_sym(node, caller_sym, class_ctx)
        if caller_sym and node.type == "call_expression":
            self._record_rust_call(
                node, caller_sym, class_ctx, frames, own_fields, rust_scope
            )
        for child in node.children:
            self.walk_rust(
                child, caller_sym, class_ctx, rust_scope, frames, own_fields
            )
        self._rust_bind_declared(node, enclosing)

    def _rust_child_frames(self, node: Node, frames: Frames) -> Frames:
        """The frames in force inside *node*, after its scope and parameter entry."""
        if resets_scope(node, "rust"):
            frames = ()
        if opens_scope(node, "rust"):
            frames = frames + ({},)
        return self._enter(node, frames)

    def _rust_child_scope(
        self, node: Node, rust_scope: tuple[str, ...]
    ) -> tuple[str, ...]:
        return rust_scope + (_scope_id(node),) if _is_scope_node(node) else rust_scope

    def _rust_owner_fields(
        self,
        node: Node,
        class_ctx: str,
        own_fields: dict[str, Binding] | None,
    ) -> tuple[str, dict[str, Binding] | None]:
        """The class and own fields an `impl` block gives its children."""
        if node.type != "impl_item":
            return class_ctx, own_fields
        type_node = node.child_by_field_name("type")
        if type_node is not None:
            class_ctx = _extract_rust_type_name(type_node, self.data) or class_ctx
        return class_ctx, self._rust_fields(class_ctx)

    def _rust_caller_sym(self, node: Node, caller_sym: str, class_ctx: str) -> str:
        """The symbol of the function a `function_item` opens."""
        if node.type != "function_item":
            return caller_sym
        fn_name = _child_text(node, "name", self.data)
        if not fn_name:
            return caller_sym
        return self._caller_symbol(fn_name, class_ctx) or caller_sym

    def _rust_bind_declared(
        self, node: Node, enclosing: dict[str, Binding] | None
    ) -> None:
        """A nested name is visible to the frame its enclosing node opened."""
        if enclosing is None:
            return
        decls = declared_bindings(node, self.data, "rust")
        if decls:
            enclosing.update(decls)

    def _rust_fields(self, class_ctx: str) -> dict[str, Binding]:
        table = self.file_imports.class_fields.get(class_ctx) if class_ctx else None
        if not table:
            return {}
        return {name: make_binding(text, "rust") for name, text in table.items()}

    def _record_rust_call(
        self,
        node: Node,
        caller_sym: str,
        class_ctx: str,
        frames: Frames,
        own_fields: dict[str, Binding] | None,
        rust_scope: tuple[str, ...],
    ) -> None:
        callee, chain, separator = _rust_call_target(node, self.data)
        if not callee:
            return
        inline_names = _inline_module_names(node, self.data)
        target = self.rust_resolver.resolve_rust(
            callee, chain, separator, class_ctx, frames, own_fields,
            rust_scope, inline_names,
        )
        if target and target != caller_sym and (caller_sym, target) not in self._seen:
            self._seen.add((caller_sym, target))
            self.edges.append(CallEdge(caller_path=caller_sym, callee_path=target))


def extract_rust_call_edges(
    text: str,
    rel_path: str,
    file_imports: FileImports | None,
    tl_lookup: dict[tuple[str, str], str],
    method_lookup: dict[tuple[str, str, str], str],
    imported_files: set[str] | None = None,
    symbol_index: PolyglotSymbolIndex | None = None,
) -> list[CallEdge]:
    """Extract intra-project Rust CallEdges for one file."""
    tree, data = _parse_tree(text, "rust")
    if tree is None:
        return []
    index = symbol_index or build_symbol_index(tl_lookup, method_lookup)
    bound = file_imports or FileImports()
    file_set = set(bound.file_set) if bound.file_set else _index_file_set(index)
    resolver = _RustCallResolver(
        rel_path,
        bound,
        index,
        tuple(sorted(imported_files or ())),
        file_variable_types(tree.root_node, data, "rust"),
        file_set,
        frozenset(
            _clean_name(_child_text(child, "name", data))
            for child in tree.root_node.children
            if child.type == "function_item"
        ),
    )
    walker = _RustCallEdgeWalker(data, rel_path, tl_lookup, method_lookup, resolver)
    walker.walk_rust(tree.root_node)
    return walker.edges
