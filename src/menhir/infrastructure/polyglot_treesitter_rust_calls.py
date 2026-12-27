"""Rust call edges: module and block scopes, `use` bindings, written type paths and fields.

Part of menhir.infrastructure.polyglot_treesitter; the module paths come from
`polyglot_treesitter_rust`, which binds the imports.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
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
from menhir.infrastructure.polyglot_treesitter_file_vars import file_variable_types
from menhir.infrastructure.polyglot_treesitter_resolve import (
    HIDDEN,
    PolyglotSymbolIndex,
    build_symbol_index,
)
from menhir.infrastructure.polyglot_treesitter_rust import (
    _ResolvedPath,
    _child_text,
    _clean_name,
    _find_module_file,
    _inline_module_names,
    _is_module_body_scope,
    _is_scope_node,
    _lookup_targets,
    _resolve_from_module_target,
    _resolve_path_segments,
    _rust_use_leaves,
    _scope_id,
    _text,
    _visible_open_files,
    _visible_scopes,
    rust_crate_root_parts,
    rust_module_parts,
    rust_scope_at,
)
from menhir.infrastructure.polyglot_treesitter_rust_types import (
    resolve_rust_field_type,
    resolve_rust_type_path,
)
from menhir.infrastructure.polyglot_treesitter_rust_uses import (
    CFG_HIDDEN,
    OWN_FN,
    ModulePath,
    RustModuleItems,
    rust_module_items,
)
from menhir.infrastructure.polyglot_treesitter_scope import (
    Binding,
    Frames,
    declared_bindings,
    lookup,
    make_binding,
    opens_scope,
    resets_scope,
)
from menhir.infrastructure.polyglot_treesitter_symbols import _extract_rust_type_name
from menhir.infrastructure.project_scanner_core import CallEdge

if TYPE_CHECKING:
        from tree_sitter import Node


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
        module_items: RustModuleItems | None = None,
    ) -> None:
        super().__init__("rust", rel_path, file_imports, index, imported, file_types)
        self.module_items = module_items if module_items is not None else RustModuleItems()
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
                callee, chain, class_ctx, frames, own_fields, rust_scope, inline_names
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
        own = self.index.find_method(self.rel_path, typ, callee)
        if own:
            paths.append(own)
        for file in _visible_open_files(self.file_imports, rust_scope):
            hit = self.index.find_method(file, typ, callee)
            if hit:
                paths.append(hit)
        return self._exact(paths)

    def _method_of_type_scoped(
        self, typ: str, callee: str, rust_scope: tuple[str, ...],
        inline_names: tuple[str, ...],
    ) -> str | None:
        if "::" in typ:
            return self._qualified_type_method(typ, callee, rust_scope, inline_names)
        targets = self._lookup_targets(rust_scope, typ)
        if targets:
            return self._imported_type_method(targets, typ, callee)
        return self._type_methods_scoped(typ, callee, rust_scope)

    def _imported_type_method(
        self, targets: set[ImportTarget], typ: str, callee: str
    ) -> str | None:
        """A method the imported type's own file holds, else one imported file's `impl`."""
        own = [self._typed_method(target, typ, callee) for target in targets]
        if any(own):
            return self._exact(own)
        owners = {(target.file, target.name or typ) for target in targets}
        if len(owners) != 1:
            return None
        declaring, type_name = next(iter(owners))
        hits: list[str] = []
        for file in self.imported:
            hit = self.index.find_method(file, type_name, callee)
            imports = self.index.file_imports.get(file)
            bound = imports.targets((), type_name) if imports is not None else set()
            if hit and bound and all(target.file == declaring for target in bound):
                hits.append(hit)
        return self._exact(hits)

    def _qualified_type_method(
        self, typ: str, callee: str, rust_scope: tuple[str, ...],
        inline_names: tuple[str, ...],
    ) -> str | None:
        """A method of the type a module-qualified written path names; no last-segment match."""
        resolved = resolve_rust_type_path(
            typ,
            partial(self._type_module_path, rust_scope, inline_names),
            self._is_rust_enum,
        )
        if resolved is None:
            return None
        return self._exact([self.index.find_method(resolved.file, resolved.items[0], callee)])

    def _is_rust_enum(self, file: str, name: str) -> bool:
        return name in self.index.rust_enums.get(file, ())

    def _type_module_path(
        self, rust_scope: tuple[str, ...], inline_names: tuple[str, ...],
        segments: tuple[str, ...],
    ) -> ModulePath | None:
        """The module path a written type's segments name inside this file."""
        resolved = self._resolve_chain(list(segments), rust_scope, inline_names)
        if resolved is None:
            return None
        return ModulePath(resolved.file, resolved.items)

    def _field_call(
        self,
        callee: str,
        chain: list[str],
        class_ctx: str,
        frames: Frames,
        own_fields: dict[str, Binding] | None,
        rust_scope: tuple[str, ...],
        inline_names: tuple[str, ...],
    ) -> str | None:
        last = chain[-1]
        if len(chain) == 1 and last in _SELF_RECEIVERS:
            return self._own_method(callee, class_ctx)
        if len(chain) == 2 and chain[0] in _SELF_RECEIVERS:
            field = own_fields.get(chain[1]) if own_fields else None
            if field is None or not field.type:
                return None
            return self._method_of_type_scoped(
                field.type, callee, rust_scope, inline_names
            )
        if len(chain) > 2:
            return None
        if len(chain) == 2:
            return self._one_field_call(callee, chain[0], chain[1], frames)
        binding = lookup(frames, last)
        if binding is not None:
            return self._binding_method(binding, callee, rust_scope, inline_names)
        typ = self.file_types.get(last)
        if typ:
            return self._method_of_type_scoped(typ, callee, rust_scope, inline_names)
        targets = self._lookup_targets(rust_scope, last)
        if targets:
            return self._exact(self._qualified_target_symbol(t, callee) for t in targets)
        if last == class_ctx:
            return self._own_method(callee, class_ctx)
        return self._type_methods_scoped(last, callee, rust_scope)

    def _one_field_call(
        self, callee: str, owner: str, field: str, frames: Frames
    ) -> str | None:
        """`a.b.m()`: one typed field step, typing `b` in its struct's declaring file."""
        root = self._root_type(owner, frames)
        if root is None:
            return None
        typ, root_file = root
        struct = self._type_fields(typ, root_file)
        if struct is None:
            return None
        fields, struct_file = struct
        written = fields.get(field)
        if not written:
            return None
        imports = self.index.file_imports.get(struct_file)
        if imports is None and struct_file == self.rel_path:
            imports = self.file_imports
        declared = set(imports.class_fields) if imports is not None else set()
        declared.update(self.index.rust_enums.get(struct_file, ()))
        target = resolve_rust_field_type(written, struct_file, imports, declared)
        if target is None:
            return None
        type_file, type_name = target
        return self._imported_type_method(
            {ImportTarget(type_file, type_name)}, type_name, callee
        )

    def _binding_method(
        self, binding: Binding, callee: str, rust_scope: tuple[str, ...],
        inline_names: tuple[str, ...],
    ) -> str | None:
        if binding.targets:
            return self._exact(
                self._qualified_target_symbol(t, callee) for t in binding.targets
            )
        if not binding.type:
            return None
        return self._method_of_type_scoped(
            binding.type, callee, rust_scope, inline_names
        )

    def _qualified_target_symbol(self, target: ImportTarget, callee: str) -> str:
        if not target.file:
            return HIDDEN
        if not target.name:
            return self.index.find_function(target.file, callee)
        return self.index.find_method(target.file, target.name, callee)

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
        if not target.file:
            return HIDDEN
        if target.owner or not target.name:
            return ""
        return self.index.find_function(target.file, target.name)

    def _open_function_scoped(
        self, callee: str, rust_scope: tuple[str, ...]
    ) -> str | None:
        paths: list[str] = []
        for file in (self.rel_path, *_visible_open_files(self.file_imports, rust_scope)):
            hit = self.index.find_function(file, callee)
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
            # Rust rejects a `use` and an own `fn` naming the same value in one module body, so
            # beside such a function the binding is a module or type (`use std::process; fn
            # process()`), unless the `use` sits in a function body and shadows the module's `fn`.
            binding_scope = self._binding_scope(rust_scope, callee)
            if binding_scope is not None and _is_module_body_scope(binding_scope):
                verdict = self.module_items.own_fn_verdict(rust_scope, callee)
                if verdict == CFG_HIDDEN:
                    return None
                if verdict == OWN_FN:
                    return own
            return self._exact(self._bound_function(t) for t in targets)
        if own:
            return own
        return self._open_function_scoped(callee, rust_scope)

    def _binding_scope(
        self, rust_scope: tuple[str, ...], name: str
    ) -> tuple[str, ...] | None:
        """The innermost visible scope whose binding supplies *name*, `None` when none does."""
        for visible in _visible_scopes(self.file_imports, rust_scope):
            if self.file_imports.targets(visible, name):
                return visible
        return None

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
            if any(not target.file for target in targets):
                return None  # outside the repository: a candidate of its own, never this module
            module_targets = [
                target for target in targets
                if not target.name and target.file
            ]
            if module_targets:
                results = {
                    _resolve_from_module_target(
                        target.file, tuple(chain[1:]), self.crate_root,
                        self.file_set, self.rel_path,
                    )
                    for target in module_targets
                }
                return next(iter(results)) if len(results) == 1 else None
            named = {(target.file, target.name) for target in targets}
            if len(named) != 1:
                return None
            file, name = next(iter(named))
            return _ResolvedPath(file, (name, *chain[1:]))
        child = self._child_module_path(chain, inline_names)
        if child is not None:
            return child
        if first in self.index.rust_enums.get(self.rel_path, ()):
            return _ResolvedPath(self.rel_path, tuple(chain))
        return None

    def _child_module_path(
        self, chain: list[str], inline_names: tuple[str, ...]
    ) -> _ResolvedPath | None:
        """The child module of the current module the chain's first segment names, else None.

        A path whose first segment is not `crate`, `self`, `super` or a `use`-bound name
        starts at the current module: an unbound name names a child module or nothing at
        all, never a module beside the crate root.
        """
        child = self.file_module + inline_names + (chain[0],)
        found = _find_module_file(child, self.crate_root, self.file_set, self.rel_path)
        if not found:
            return None
        return _resolve_from_module_target(
            found, tuple(chain[1:]), self.crate_root, self.file_set, self.rel_path,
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


@dataclass(frozen=True, slots=True)
class _RustContext:
    """What surrounds a node: its function, its class, its `use` scope and the names in scope."""

    caller_sym: str = ""
    class_ctx: str = ""
    rust_scope: tuple[str, ...] = ()
    frames: Frames = ()
    own_fields: dict[str, Binding] | None = None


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

    def walk_rust(self, root: Node) -> None:
        """Visit the file depth first; what a node declares is bound once its children are done."""
        visits: list[tuple[Node, _RustContext, bool]] = [(root, _RustContext(), False)]
        while visits:
            node, context, leaving = visits.pop()
            if leaving:
                self._rust_bind_declared(node, context.frames[-1])
                continue
            if context.frames:
                visits.append((node, context, True))
            inner = self._enter_rust_node(node, context)
            visits.extend((child, inner, False) for child in reversed(node.children))

    def _enter_rust_node(self, node: Node, context: _RustContext) -> _RustContext:
        """Record the call *node* makes, if any; the context its children are visited in."""
        frames = self._rust_child_frames(node, context.frames)
        rust_scope = self._rust_child_scope(node, context.rust_scope)
        class_ctx, own_fields = self._rust_owner_fields(node, context.class_ctx, context.own_fields)
        caller_sym = self._rust_caller_sym(node, context.caller_sym, class_ctx)
        if caller_sym and node.type == "call_expression":
            self._record_rust_call(
                node, caller_sym, class_ctx, frames, own_fields, rust_scope
            )
        return _RustContext(caller_sym, class_ctx, rust_scope, frames, own_fields)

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
        """The class and own fields an `impl` block or a trait gives its children."""
        if node.type == "trait_item":
            return _child_text(node, "name", self.data), {}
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
        self, node: Node, enclosing: dict[str, Binding]
    ) -> None:
        """A nested name is visible to the frame its enclosing node opened."""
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


def _use_declaration_locals(node: Node, data: bytes) -> tuple[str, ...]:
    """The local names one `use_declaration` binds."""
    argument = node.child_by_field_name("argument")
    return tuple(leaf.local for leaf in _rust_use_leaves(argument, data) if leaf.local)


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
        rust_module_items(tree, data, rust_scope_at, _use_declaration_locals),
    )
    walker = _RustCallEdgeWalker(data, rel_path, tl_lookup, method_lookup, resolver)
    walker.walk_rust(tree.root_node)
    return walker.edges
