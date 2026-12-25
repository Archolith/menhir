"""Scoped call-edge resolution for the non-Rust polyglot languages.

Part of menhir.infrastructure.polyglot_treesitter; Rust call resolution lives in
`polyglot_treesitter_rust_calls` and is dispatched by the facade.

A call edge exists only when the language's scoping rules name one definition: a name that is
explicitly bound and whose target does not hold that definition gets no edge, never a file or
method that merely shares the name.
"""
from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING

from menhir.infrastructure.polyglot_treesitter_bindings import FileImports, ImportTarget
from menhir.infrastructure.polyglot_treesitter_chain import (
    MemberChainMixin,
    split_receivers,
)
from menhir.infrastructure.polyglot_treesitter_core import (
    _C_CPP_LANGS,
    _IMPLICIT_THIS_LANGS,
    _JVM_LANGS,
    _TS_JS_LANGS,
    _child_text_by_field,
    _first_child_of_types,
    _node_text,
    _parse_tree,
)
from menhir.infrastructure.polyglot_treesitter_fields import class_fields_of
from menhir.infrastructure.polyglot_treesitter_file_vars import file_variable_types
from menhir.infrastructure.polyglot_treesitter_js import JsModules, JsRef
from menhir.infrastructure.polyglot_treesitter_resolve import (
    HIDDEN,
    PolyglotSymbolIndex,
    _unique,
    build_symbol_index,
)
from menhir.infrastructure.polyglot_treesitter_scope import (
    Binding,
    Frames,
    declared_bindings,
    hoisted_bindings,
    kotlin_package_call,
    lookup,
    make_binding,
    opens_scope,
    parameter_bindings,
    resets_scope,
)
from menhir.infrastructure.polyglot_treesitter_symbols import (
    _extract_c_declarator_name,
    _extract_go_receiver_name,
    _extract_go_receiver_type,
)
from menhir.infrastructure.project_scanner_core import CallEdge

if TYPE_CHECKING:
    from tree_sitter import Node

_FIELD_FRAME_LANGS = _C_CPP_LANGS | {"java", "kotlin"}
_SEPARATORS = ("::", "->", ".")
_CLASS_CONTEXT_TYPES = frozenset({
    "class_declaration", "class", "record_declaration", "object_declaration",
    "class_specifier", "struct_specifier", "object_literal", "class_body",
    "function_definition", "method_declaration",
})
_FUNCTION_CONTEXT_TYPES = frozenset({
    "function_declaration", "generator_function_declaration", "method_definition",
    "variable_declarator", "method_declaration", "function_definition",
})
# Not `function_declarator`: a prototype's or function type's parameter names stay in its list.
_C_PARAMETER_TYPES = frozenset({"lambda_expression", "function_definition"})
_C_DECLARED_TYPES = frozenset({"declaration", "parameter_list", "identifier"})
#: Functions with a `this` of their own. A method has one too, of its class or its object.
_OWN_THIS = frozenset({"function_declaration", "generator_function_declaration", "function_expression", "function", "generator_function"})


class _CallResolver(MemberChainMixin):
    """Resolves one call site in one file under the language's scoping rules."""

    def __init__(
        self,
        lang: str,
        rel_path: str,
        file_imports: FileImports,
        index: PolyglotSymbolIndex,
        imported: tuple[str, ...],
        file_types: dict[str, str],
        js_modules: JsModules,
    ) -> None:
        self.lang = lang
        self.rel_path = rel_path
        self.file_imports = file_imports
        self.index = index
        self.imported = imported
        self.file_types = file_types
        self.js_modules = js_modules

    def resolve(
        self,
        callee: str,
        chain: list[str],
        op: str,
        class_ctx: str,
        recv_var: str,
        frames: Frames,
        own_fields: dict[str, Binding] | None,
        package_call: bool = False,
    ) -> str | None:
        if not chain:
            return self._bare(callee, class_ctx, frames, package_call)
        if len(chain) == 1:
            return self._qualified(callee, chain[0], op, class_ctx, recv_var, frames)
        return self._member_chain(callee, chain, op, class_ctx, recv_var, frames, own_fields)

    # --- bare calls --------------------------------------------------------------------------

    def _hides_bare(self, binding: Binding) -> bool:
        """Whether a binding of this name makes a bare call unresolved.

        Java keeps methods and variables in separate namespaces; a Kotlin binding only hides
        a callable name when it can be invoked itself; other languages keep plain shadowing.
        """
        if self.lang == "java":
            return False
        if self.lang == "kotlin":
            return binding.invokable
        return True

    def _bare(
        self, callee: str, class_ctx: str, frames: Frames, package_call: bool
    ) -> str | None:
        binding = lookup(frames, callee)
        if binding is not None and self._hides_bare(binding):
            if binding.targets:
                return self._exact(self._bare_symbol(target) for target in binding.targets)
            return None
        if class_ctx and self.lang in _IMPLICIT_THIS_LANGS:
            hit = self._own_method(callee, class_ctx)
            if hit:
                return hit
        targets = self.file_imports.targets((), callee)
        if targets:
            return self._exact(self._bare_symbol(target) for target in targets)
        hit = self.index.functions.get(self.rel_path, {}).get(callee)
        if hit:
            return hit
        decided, hit = self._package_function(callee, package_call)
        if decided:
            return hit
        return self._open_function(callee)

    def _bare_symbol(self, target: ImportTarget) -> str:
        """The exact definition a bound name names: a member of `owner`, else a function."""
        if not target.file:
            return HIDDEN
        if target.owner:
            return self.index.find_method(target.file, target.owner, target.name)
        if self.lang in _TS_JS_LANGS:
            return self._ts_function(target.file, target.name)
        return self.index.find_function(target.file, target.name)

    def _ts_function(self, file: str, name: str) -> str:
        """A function of *file*, or a method written in its `module.exports = { .. }`."""
        if self.js_modules.is_object_method(JsRef(file, name)):
            return self.index.find_function(file, name) or self.index.find_method(file, "", name)
        return self.index.find_function(file, name)

    def _open_function(self, callee: str) -> str | None:
        """A top-level function of exactly one open file; a `static` C function of a companion
        source reached only through its header is not open."""
        paths: list[str] = []
        hidden = self.file_imports.open_in((), companion_only=True) - {self.rel_path}
        for file in (self.rel_path, *self.file_imports.open_in(())):
            if file in hidden and callee in self.index.static_functions.get(file, ()):
                continue
            sp = self.index.find_function(file, callee)
            if sp:
                paths.append(sp)
        return _unique(paths)

    def _package_function(self, callee: str, package_call: bool) -> tuple[bool, str | None]:
        """`(decided, path)`: a function of the same declared package; several decide nothing."""
        key = self._package_key()
        if key is None:
            return False, None
        if any(  # past the symbol cap: it may hold the function too
            f in self.index.unindexed_files and f != self.rel_path and self._package_file_visible(f)
            for f in self.index.package_files.get(key, ())
        ):
            return True, None
        table = self.index.package_functions.get(key, {}).get(callee, {})
        paths = [
            sp for file, sp in table.items()
            if file != self.rel_path and self._package_file_visible(file)
            and callee not in self.index.private_functions.get(file, ())
        ]
        if not paths:
            return False, None
        if self.lang == "kotlin":
            return True, _unique(paths) if package_call else None
        return True, _unique(paths)

    def _package_key(self) -> tuple[str, ...] | None:
        """The same-package key this file's language scopes by, else None."""
        package = self.file_imports.package
        if not package:
            return None
        if self.lang == "go":
            return ("go", os.path.dirname(self.rel_path), package)
        if self.lang == "kotlin":
            return ("kotlin", package)
        return None

    def _package_file_visible(self, file: str) -> bool:
        """Go `_test.go` files count only for a `_test.go` caller."""
        if self.lang != "go" or self.rel_path.endswith("_test.go"):
            return True
        return not file.endswith("_test.go")

    # --- qualified calls ---------------------------------------------------------------------

    def _qualified(
        self,
        callee: str,
        q: str,
        op: str,
        class_ctx: str,
        recv_var: str,
        frames: Frames,
    ) -> str | None:
        if q == "this" or (recv_var and q == recv_var and lookup(frames, q) is None):
            return self._own_method(callee, class_ctx)
        binding = None if op == "::" and self.lang in _C_CPP_LANGS else lookup(frames, q)
        if binding is not None:
            return self._binding_method(binding, callee, op)
        if q in self.file_types:
            return self._method_of_type(self.file_types[q], callee) if self.file_types[q] else None
        targets = self.file_imports.targets((), q)
        if targets:
            return self._exact(self._qualified_symbol(t, callee) for t in targets)
        if self.lang in _C_CPP_LANGS and op != "::":
            return None
        if q == class_ctx:
            return self._own_method(callee, class_ctx)
        return self._type_methods(q, callee)

    def _binding_method(self, binding: Binding, callee: str, op: str) -> str | None:
        """The method a bound receiver names; a bound name stops the search here."""
        if binding.targets:
            return self._exact(self._qualified_symbol(t, callee) for t in binding.targets)
        typ = self._binding_type(binding, op)
        if not typ:
            return None
        return self._method_of_type(typ, callee, binding.file)

    def _binding_type(self, binding: Binding, op: str) -> str | None:
        """The type a receiver uses; a smart pointer uses its pointee only with `->`."""
        if binding.pointee:
            return binding.pointee if op == "->" else None
        return binding.type

    def _qualified_symbol(self, target: ImportTarget, callee: str) -> str:
        """The exact symbol `Q.f` names: a module's top-level function, else a method."""
        if not target.file:
            return HIDDEN
        if self.lang in _TS_JS_LANGS:
            return self._ts_imported_symbol(target, callee)
        if not target.name:
            return self.index.find_function(target.file, callee)
        return self.index.find_method(target.file, target.name, callee)

    def _ts_imported_symbol(self, target: ImportTarget, callee: str) -> str:
        """`x.f` for an imported `x`: what the module exports as f, or a method of the class x."""
        if not target.name:
            file, name = self._ts_exported(target.file, callee)
            return self._ts_function(file, name) if file else ""
        ref = JsRef(target.file, target.name)
        method = self.index.find_method(target.file, target.name, callee)
        if method or target.file == self.rel_path:
            return method
        built = ref if self._type_declares(*ref) else self.js_modules.built_from(ref)
        if built is not None and (method := self._ts_class_method(built, callee)) is not None:
            return method
        # An object, or a class whose parent is unclear: the one function of that name in the file that makes it.
        return _unique([
            *self.index.methods_by_name.get(target.file, {}).get(callee, []),
            *filter(None, [self.index.functions.get(target.file, {}).get(callee)]),
        ]) or ""

    def _ts_class_method(self, cls: JsRef | None, callee: str) -> str | None:
        """The method *callee* of the class *cls* or of the nearest class it extends, None when a parent is unclear."""
        seen: set[JsRef] = set()
        while cls is not None and cls not in seen:
            seen.add(cls)
            if method := self.index.find_method(cls.path, cls.name, callee):
                return method
            if self.js_modules.has_member(cls, callee):
                # An abstract class's methods are stored without the class. Others are a field or past the cap.
                abstract = not self._type_declares(*cls)
                return self.index.find_method(cls.path, "", callee) if abstract else ""
            imports = self.index.file_imports.get(cls.path)
            if imports is not None and callee in imports.class_fields.get(cls.name, ()):
                return ""  # a field hides what the parent calls so
            cls = self.js_modules.parent(cls)
        return None if cls is None else ""

    def _own_method(self, callee: str, class_ctx: str) -> str | None:
        if not class_ctx:
            return None
        return self.index.methods.get(self.rel_path, {}).get((class_ctx, callee))

    # --- types ---------------------------------------------------------------------------------

    def _method_of_type(
        self, typ: str, callee: str, declaring_file: str = ""
    ) -> str | None:
        """The method (T, f), through T's own import binding when it has one.

        Go keeps the type's package qualifier and resolves the package through the
        declaring file's binding; an unqualified Go field type is searched in the
        declaring file's package. Java/Kotlin/TS names resolve by their full name.
        """
        if self.lang in _JVM_LANGS or (self.lang in _TS_JS_LANGS and "." in typ):
            return self._type_methods(typ, callee, declaring_file)
        qualifier = ""
        if self.lang == "go" and "." in typ:
            qualifier, typ = typ.rsplit(".", 1)
        imports = self.file_imports
        if declaring_file:
            imports = self.index.file_imports.get(declaring_file, imports)
        targets = imports.type_targets(qualifier or typ)
        if targets:
            return self._exact(self._typed_method(t, typ, callee) for t in targets)
        if qualifier:
            return None  # a Go package this file does not import from the repo
        if declaring_file and self.lang == "go":
            return self._package_type_methods(typ, callee, declaring_file)
        return self._type_methods(typ, callee, declaring_file)

    def _package_type_methods(self, typ: str, callee: str, declaring_file: str) -> str | None:
        """A method of a Go type of the declaring file's package."""
        imports = self.index.file_imports.get(declaring_file)
        if imports is None or not imports.package:
            return None
        key = ("go", os.path.dirname(declaring_file), imports.package)
        paths = [
            self.index.methods.get(file, {}).get((typ, callee), "")
            for file in self.index.package_files.get(key, ())
            if self._package_file_visible(file)
        ]
        return _unique([path for path in paths if path])

    def _typed_method(self, target: ImportTarget, typ: str, callee: str) -> str:
        """A method of the imported type: the target records the type's original name."""
        if not target.file:
            return HIDDEN
        if not target.name and self.lang in _TS_JS_LANGS:
            return ""  # a module is not a type
        return self.index.find_method(target.file, target.name or typ, callee)

    def _type_methods(
        self, typ: str, callee: str, declaring_file: str = ""
    ) -> str | None:
        if self.lang in _JVM_LANGS or (self.lang in _TS_JS_LANGS and "." in typ):
            candidates = self._type_candidates(typ, declaring_file or self.rel_path)
            return self._exact(
                self.index.find_method(file, cls, callee) for file, cls in candidates
            )
        if self.lang in _TS_JS_LANGS:  # an import shows only the names it binds
            return self.index.find_method(declaring_file or self.rel_path, typ, callee) or None
        paths: list[str] = []
        for file in (self.rel_path, *self.imported):
            sp = self.index.find_method(file, typ, callee)
            if sp:
                paths.append(sp)
        return _unique(paths)

    @staticmethod
    def _exact(paths: Iterable[str]) -> str | None:
        """Across targets: one distinct path resolves, several or none do not.

        A target outside the repository maps to HIDDEN, so beside a definition it stays ambiguous.
        """
        distinct = list(dict.fromkeys(p for p in paths if p))
        return distinct[0] if len(distinct) == 1 and distinct[0] != HIDDEN else None


def _chain(text: str) -> list[str]:
    return split_receivers(text)


def _last_separator(raw: str) -> tuple[int, str]:
    """The rightmost receiver operator of *raw* and its index."""
    cut, op = -1, ""
    for sep in _SEPARATORS:
        index = raw.rfind(sep)
        if index > cut:
            cut, op = index, sep
    return cut, op


def _call_target(node: Node, data: bytes, lang: str) -> tuple[str, list[str], str]:
    """`(callee name, receiver chain, last separator)`: the chain is kept for non-Rust calls."""
    if lang == "java" and node.type == "method_invocation":
        name = _child_text_by_field(node, "name", data)
        return name, _chain(_child_text_by_field(node, "object", data)), "."
    fn_node = node.child_by_field_name("function")
    if fn_node is None and node.children:
        fn_node = node.children[0]
    if fn_node is None:
        return "", [], ""
    raw = _node_text(fn_node, data).strip()
    cut, op = _last_separator(raw)
    if cut < 0:
        return raw, [], ""
    head, tail = raw[:cut], raw[cut + len(op):]
    return tail.strip(), _chain(head), op


def _field_binding(binding: Binding, file: str) -> Binding:
    return replace(binding, file=file) if file else binding


def _this_class(node: Node, name: str, data: bytes) -> str:
    """The class of `const x = this` or `self = this`, "" where `this` is no instance of a named one."""
    target, value, parent = node.child_by_field_name("name"), node.child_by_field_name("value"), node.parent
    if value is None or value.type != "this" or parent is None:
        return ""
    if target is None or target.type != "identifier":
        return ""  # `const { x } = this` is a field
    if name != "self" and parent.children[0].type != "const":
        return ""  # may hold something else later
    while parent is not None and parent.type != "class_body":
        if parent.type in _OWN_THIS or (parent.type == "method_definition" and parent.parent.type == "object"):
            return ""
        parent = parent.parent
    return _child_text_by_field(parent.parent, "name", data) if parent is not None else ""


class _CallEdgeWalker:
    """Walks one parsed file and records a CallEdge for each call the rules resolve."""

    def __init__(
        self,
        lang: str,
        data: bytes,
        rel_path: str,
        tl_lookup: dict[tuple[str, str], str],
        method_lookup: dict[tuple[str, str, str], str],
        resolver: _CallResolver,
    ) -> None:
        self.lang = lang
        self.data = data
        self.rel_path = rel_path
        self.tl_lookup = tl_lookup
        self.method_lookup = method_lookup
        self.resolver = resolver
        self.index = resolver.index
        self.file_imports = resolver.file_imports
        self.edges: list[CallEdge] = []
        self._seen: set[tuple[str, str]] = set()

    def walk(
        self,
        node: Node,
        caller_sym: str = "",
        class_ctx: str = "",
        recv_var: str = "",
        frames: Frames = (),
        own_fields: dict[str, Binding] | None = None,
    ) -> None:
        enclosing = frames[-1] if frames else None
        enclosing_sym = caller_sym
        kind = node.type
        if resets_scope(node, self.lang):
            frames = ()
        if opens_scope(node, self.lang):
            frames = frames + ({},)
        class_ctx, recv_var, own_fields, frames = self._class_scope(
            node, kind, class_ctx, recv_var, own_fields, frames
        )
        caller_sym = self._function_scope(node, kind, class_ctx, caller_sym)
        frames = self._enter(node, frames, caller_sym)
        if caller_sym and kind in ("call_expression", "method_invocation"):
            self._record_call(node, caller_sym, class_ctx, recv_var, frames, own_fields)
        for child in node.named_children:
            self.walk(child, caller_sym, class_ctx, recv_var, frames, own_fields)
        decls = self._declared(node, kind)
        if decls and enclosing is not None:
            enclosing.update(
                {
                    name: self._local_fn_binding(name, binding, enclosing_sym)
                    for name, binding in decls
                }
            )

    def _class_scope(
        self,
        node: Node,
        kind: str,
        class_ctx: str,
        recv_var: str,
        own_fields: dict[str, Binding] | None,
        frames: Frames,
    ) -> tuple[str, str, dict[str, Binding] | None, Frames]:
        """The class context and field frame a class-like node introduces, else unchanged."""
        if kind not in _CLASS_CONTEXT_TYPES:
            return class_ctx, recv_var, own_fields, frames
        class_ctx, recv_var, fields = self._class_context(node, class_ctx, recv_var)
        if fields is None:
            return class_ctx, recv_var, own_fields, frames
        own_fields = fields  # `this.x` never reads an enclosing class; a bare name does, by frame
        if self.lang in _FIELD_FRAME_LANGS:
            frames = frames + ({**fields},)
        return class_ctx, recv_var, own_fields, frames

    def _function_scope(self, node: Node, kind: str, class_ctx: str, caller_sym: str) -> str:
        """The caller symbol a function-like node names, else the enclosing one."""
        if kind not in _FUNCTION_CONTEXT_TYPES:
            return caller_sym
        fn_name, class_ctx = self._function_context(node, class_ctx)
        if fn_name:
            return self._caller_symbol(fn_name, class_ctx) or caller_sym
        return caller_sym

    def _declared(self, node: Node, kind: str) -> list[tuple[str, Binding]]:
        """Names *node* declares, skipping the C/C++ dispatch for types it cannot declare."""
        if self.lang in _C_CPP_LANGS and kind not in _C_DECLARED_TYPES and not kind.endswith("declarator"):
            return []
        return declared_bindings(node, self.data, self.lang)

    def _enter(self, node: Node, frames: Frames, caller_sym: str = "") -> Frames:
        """Bind a node's parameters, hoisted names and local functions into its own frame."""
        if not frames:
            return frames
        frame = frames[-1]
        kind = node.type
        if kind in _C_PARAMETER_TYPES or self.lang not in _C_CPP_LANGS:
            for name, binding in parameter_bindings(node, self.data, self.lang):
                frame[name] = binding
        if self.lang in _TS_JS_LANGS:
            for hoist_node, name, binding in hoisted_bindings(node, self.data, self.lang):
                hoisted = self._hoisted_binding(hoist_node, name, binding)
                frame[name] = self._local_fn_binding(name, hoisted, caller_sym)
        if self.lang == "kotlin" and kind == "function_declaration":
            parent = node.parent
            if parent is not None and parent.type not in ("source_file", "class_body"):
                ident = _first_child_of_types(node, ("simple_identifier",))
                name = _node_text(ident, self.data).strip() if ident is not None else ""
                if name:
                    frame[name] = self._local_fn_binding(name, Binding(local_fn=True), caller_sym)
        return frames

    def _hoisted_binding(self, node: Node, name: str, binding: Binding) -> Binding:
        """A JS/TS declarator that is a `require` carries its import targets; `self = this` its class."""
        if node.type == "variable_declarator":
            if own := _this_class(node, name, self.data):
                return Binding(type=own, targets=frozenset({ImportTarget(self.rel_path, own)}))
            targets = self.file_imports.targets(("require", str(node.start_byte)), name)
            if targets:
                return Binding(targets=frozenset(targets))
        return binding

    def _local_fn_binding(self, name: str, binding: Binding, enclosing: str) -> Binding:
        """A locally defined function names this file's symbol of that name, when the file's
        symbol table holds that definition: never a name nested in a named function or class."""
        if not binding.local_fn or enclosing or binding.targets:
            return binding
        return replace(binding, targets=frozenset({ImportTarget(self.rel_path, name)}))

    def _class_context(
        self, node: Node, class_ctx: str, recv_var: str
    ) -> tuple[str, str, dict[str, Binding] | None]:
        declared = self._declared_class_name(node)
        if declared is not None:
            name = declared or class_ctx
            return name, recv_var, self._fields_of(name, node)
        if self._is_anonymous_class(node):
            return class_ctx, recv_var, self._fields_of("", node)
        qual_cls = self._c_qualified_class(node)
        if qual_cls:
            return qual_cls, recv_var, self._fields_of(qual_cls)
        receiver = self._go_receiver(node)
        if receiver is not None:
            rtype, rname = receiver
            return rtype, rname, self._fields_of(rtype)
        return class_ctx, recv_var, None

    def _declared_class_name(self, node: Node) -> str | None:
        """The written name of a class-like declaration, None when the node declares none."""
        nt, lang, data = node.type, self.lang, self.data
        if lang in _TS_JS_LANGS and nt in ("class_declaration", "class"):
            return _child_text_by_field(node, "name", data)
        if lang == "java" and nt in ("class_declaration", "record_declaration"):
            return _child_text_by_field(node, "name", data)
        if lang == "kotlin" and nt in ("class_declaration", "object_declaration"):
            ident = _first_child_of_types(node, ("type_identifier", "simple_identifier"))
            return _node_text(ident, data).strip() if ident is not None else ""
        if lang in _C_CPP_LANGS and nt in ("class_specifier", "struct_specifier"):
            return _child_text_by_field(node, "name", data)
        return None

    def _is_anonymous_class(self, node: Node) -> bool:
        """A Kotlin object literal or a Java anonymous class body."""
        if self.lang == "kotlin":
            return node.type == "object_literal"
        if self.lang == "java":
            parent = node.parent
            return (
                node.type == "class_body"
                and parent is not None
                and parent.type == "object_creation_expression"
            )
        return False

    def _c_qualified_class(self, node: Node) -> str:
        """The class a C/C++ out-of-line function definition qualifies, else `""`."""
        if self.lang not in _C_CPP_LANGS or node.type != "function_definition":
            return ""
        decl = node.child_by_field_name("declarator")
        _fn_name, qual_cls = _extract_c_declarator_name(decl, self.data)
        return qual_cls

    def _go_receiver(self, node: Node) -> tuple[str, str] | None:
        """`(type, name)` of a Go method declaration's receiver, else None."""
        if self.lang != "go" or node.type != "method_declaration":
            return None
        recv = node.child_by_field_name("receiver")
        if recv is None:
            return None
        rtype = _extract_go_receiver_type(recv, self.data)
        return rtype, _extract_go_receiver_name(recv, self.data)

    # --- fields ------------------------------------------------------------------------------

    def _fields_of(self, name: str, node: Node | None = None) -> dict[str, Binding] | None:
        """The field frame of a named class or an anonymous class node."""
        lang = self.lang
        if name and lang in _TS_JS_LANGS | {"java", "kotlin"}:
            table = self.file_imports.class_fields.get(name)
            if table is not None:
                return {key: make_binding(text, lang) for key, text in table.items()}
        if node is not None:
            table = class_fields_of(node, self.data, lang)
            if table is not None:
                return {key: make_binding(text, lang) for key, text in table.items()}
        if not name:
            return None
        if lang in _C_CPP_LANGS:
            own = self.file_imports.class_fields.get(name)
            if own is not None:
                return {key: make_binding(text, lang) for key, text in own.items()}
            open_tables = [
                ("", table)
                for file in sorted(self.file_imports.open_in(()))
                if (table := self.index.file_imports.get(file)) is not None
                and name in table.class_fields
            ]
            return self._merged_fields(open_tables, name)
        if lang == "go":
            own = self.file_imports.class_fields.get(name)
            if own is not None:
                return {key: make_binding(text, lang) for key, text in own.items()}
            package_tables = [
                (file, table)
                for file in self._package_files()
                if (table := self.index.file_imports.get(file)) is not None
                and name in table.class_fields
            ]
            return self._merged_fields(package_tables, name)
        return None

    def _merged_fields(
        self, sources: list[tuple[str, FileImports]], name: str
    ) -> dict[str, Binding] | None:
        """Fields of one declaring file, or every name unknown when several declare it."""
        tables = [(file, table.class_fields[name]) for file, table in sources]
        if not tables:
            return None
        if len(tables) == 1:
            file, fields = tables[0]
            return {
                key: _field_binding(make_binding(text, self.lang), file)
                for key, text in fields.items()
            }
        return {key: Binding() for _file, fields in tables for key in fields}

    def _package_files(self) -> list[str]:
        package = self.file_imports.package
        if self.lang != "go" or not package:
            return []
        key = ("go", os.path.dirname(self.rel_path), package)
        return list(self.index.package_files.get(key, ()))

    def _function_context(self, node: Node, class_ctx: str) -> tuple[str, str]:
        nt, lang, data = node.type, self.lang, self.data
        if lang in _TS_JS_LANGS and nt in (
            "function_declaration", "generator_function_declaration", "method_definition",
        ):
            return _child_text_by_field(node, "name", data), class_ctx
        if lang in _TS_JS_LANGS and nt == "variable_declarator" and not class_ctx:
            val = node.child_by_field_name("value")
            if val is not None and val.type in ("arrow_function", "function_expression", "function"):
                return _child_text_by_field(node, "name", data), class_ctx
        if lang == "kotlin" and nt == "function_declaration":
            ident = _first_child_of_types(node, ("simple_identifier",))
            name = _node_text(ident, data).strip() if ident is not None else ""
            return name, class_ctx
        if lang == "java" and nt == "method_declaration":
            return _child_text_by_field(node, "name", data), class_ctx
        if lang == "go" and nt in ("function_declaration", "method_declaration"):
            return _child_text_by_field(node, "name", data), class_ctx
        if lang in _C_CPP_LANGS and nt == "function_definition":
            decl = node.child_by_field_name("declarator")
            fn_name, qual_cls = _extract_c_declarator_name(decl, data)
            return fn_name, (qual_cls or class_ctx)
        return "", class_ctx

    def _caller_symbol(self, fn_name: str, class_ctx: str) -> str:
        """The symbol a function's calls belong to: its method, else its file symbol of that name."""
        if class_ctx and (self.rel_path, class_ctx, fn_name) in self.method_lookup:
            return self.method_lookup[(self.rel_path, class_ctx, fn_name)]
        return self.tl_lookup.get((self.rel_path, fn_name), "")

    def _record_call(
        self,
        node: Node,
        caller_sym: str,
        class_ctx: str,
        recv_var: str,
        frames: Frames,
        own_fields: dict[str, Binding] | None,
    ) -> None:
        callee, chain, op = _call_target(node, self.data, self.lang)
        if not callee:
            return
        package_call = self.lang == "kotlin" and kotlin_package_call(node)
        target = self.resolver.resolve(
            callee, chain, op, class_ctx, recv_var, frames, own_fields, package_call
        )
        if target and target != caller_sym and (caller_sym, target) not in self._seen:
            self._seen.add((caller_sym, target))
            self.edges.append(CallEdge(caller_path=caller_sym, callee_path=target))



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
    """Extract intra-project CallEdges for one non-Rust file using Tree-sitter."""
    tree, data = _parse_tree(text, lang)
    if tree is None:
        return []
    index = symbol_index or build_symbol_index(tl_lookup, method_lookup)
    resolver = _CallResolver(
        lang,
        rel_path,
        file_imports or FileImports(),
        index,
        tuple(sorted(imported_files or ())),
        file_variable_types(tree.root_node, data, lang),
        js_modules,
    )
    walker = _CallEdgeWalker(lang, data, rel_path, tl_lookup, method_lookup, resolver)
    walker.walk(tree.root_node)
    return walker.edges
