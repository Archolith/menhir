"""Scoped call-edge resolution for the polyglot languages other than Rust and TypeScript/JavaScript.

Part of menhir.infrastructure.polyglot_treesitter; Rust call resolution lives in
`polyglot_treesitter_rust_calls` and TypeScript/JavaScript in `polyglot_treesitter_js_calls`; the facade picks one.

A call edge exists only when the language's scoping rules name one definition: a name that is
explicitly bound and whose target does not hold that definition gets no edge, never a file or
method that merely shares the name.
"""
from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import dataclass, replace
from functools import cached_property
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
    _child_text_by_field,
    _first_child_of_types,
    _node_text,
    _parse_tree,
)
from menhir.infrastructure.polyglot_treesitter_fields import class_fields_of
from menhir.infrastructure.polyglot_treesitter_file_vars import file_variable_types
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
_JAVA_CONSTRUCTORS = ("constructor_declaration", "compact_constructor_declaration")
_JAVA_TYPES = ("class_declaration", "record_declaration", "interface_declaration", "enum_declaration")
_CLASS_CONTEXT_TYPES = frozenset({
    "class_declaration", "class", "record_declaration", "object_declaration",
    "class_specifier", "struct_specifier", "object_literal", "class_body",
    "function_definition", "method_declaration", "interface_declaration", "enum_declaration",
})
_FUNCTION_CONTEXT_TYPES = frozenset({
    "function_declaration", "method_declaration", "function_definition", *_JAVA_CONSTRUCTORS,
})
# Not `function_declarator`: a prototype's or function type's parameter names stay in its list.
_C_PARAMETER_TYPES = frozenset({"lambda_expression", "function_definition"})
_C_DECLARED_TYPES = frozenset({"declaration", "parameter_list", "identifier"})
#: Functions with a `this` of their own. A method has one too, of its class or its object.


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
    ) -> None:
        self.lang = lang
        self.rel_path = rel_path
        self.file_imports = file_imports
        self.index = index
        self.imported = imported
        self.file_types = file_types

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
        if self.lang == "c":
            decided, file = self.index.c_linkage.file_of(callee, self.rel_path, self._included)
            if decided:
                return self.index.functions.get(file, {}).get(callee)
        return self._open_function(callee)

    @cached_property
    def _included(self) -> set[str]:
        return self.index.c_linkage.included_by(self.rel_path)

    def _bare_symbol(self, target: ImportTarget) -> str:
        """The exact definition a bound name names: a member of `owner`, else a function."""
        if not target.file:
            return HIDDEN
        if target.owner:
            return self.index.find_method(target.file, target.owner, target.name)
        return self.index.find_function(target.file, target.name)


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
        if not target.name:
            return self.index.find_function(target.file, callee)
        return self.index.find_method(target.file, target.name, callee)


    def _own_method(self, callee: str, class_ctx: str) -> str | None:
        if not class_ctx:
            return None
        own = self.index.methods.get(self.rel_path, {}).get((class_ctx, callee))
        if own is None and self.lang == "go":  # the methods of one type can be in every file of its package
            return self._package_type_methods(class_ctx, callee, self.rel_path)
        return own

    def _dot_imported_method(self, callee: str, typ: str) -> str | None:
        """Go: a method of a type that `import . "pkg"` brings in, unless the package has that type itself."""
        key = self._package_key()
        own = self.index.package_files.get(key, ()) if key is not None else ()
        if any(typ in self.index.classes.get(file, {}) for file in own):
            return None
        return _unique([p for f in sorted(self.file_imports.open_in(())) if (p := self.index.find_method(f, typ, callee))])

    def made_class(self, name: str, class_ctx: str) -> str | None:
        """The class that `new name()` makes, or a Kotlin `name()` that is no function."""
        if self.lang in _JVM_LANGS:
            return self._inner_class(name, class_ctx) or self._exact(
                self._jvm_class(file, cls, name) for file, cls in self._type_candidates(name, self.rel_path)
            )
        return _unique([p for file in (self.rel_path, *self.imported) if (p := self.index.find_class(file, name))])

    def _inner_class(self, name: str, class_ctx: str) -> str | None:
        """The class *name* of the class that the call stands in, or of one around that."""
        own = self.index.classes.get(self.rel_path, {})
        outers = [class_ctx] if class_ctx else []
        for outer in outers:
            if found := own.get(f"{outer}.{name}"):
                return found
            outers += [o for k in own if k.endswith(f".{outer}") and (o := k.rpartition(".")[0]) not in outers]
        return None

    def _jvm_class(self, file: str, cls: str, written: str) -> str:
        """`Outer.Inner` is the nested class. `Inner` alone is one only when an import says so."""
        outer = written.rpartition(".")[0].rpartition(".")[2]
        own = self.index.classes.get(file, {})
        found = own.get(f"{outer}.{cls}") or own.get(cls) or self.index.find_class(file, cls)
        if found or not self.file_imports.targets((), written):
            return found
        return _unique([path for key, path in own.items() if key.endswith(f".{cls}")]) or ""

    # --- types ---------------------------------------------------------------------------------

    def _method_of_type(
        self, typ: str, callee: str, declaring_file: str = ""
    ) -> str | None:
        """The method (T, f), through T's own import binding when it has one.

        Go keeps the type's package qualifier and resolves the package through the
        declaring file's binding; an unqualified Go field type is searched in the
        declaring file's package. Java/Kotlin names resolve by their full name.
        """
        if self.lang in _JVM_LANGS:
            return self._type_methods(typ, callee, declaring_file)
        qualifier = ""
        if self.lang == "go" and "." in typ:
            qualifier, typ = typ.rsplit(".", 1)
        imports = self.file_imports
        if declaring_file:
            imports = self.index.file_imports.get(declaring_file, imports)
        targets = imports.targets((), qualifier or typ)
        if targets:
            return self._exact(self._typed_method(t, typ, callee) for t in targets)
        if qualifier:
            return None  # a Go package this file does not import from the repo
        if self.lang == "go":
            if not declaring_file:
                return self._own_method(callee, typ) or self._dot_imported_method(callee, typ)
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
        return self.index.find_method(target.file, target.name or typ, callee)

    def _type_methods(
        self, typ: str, callee: str, declaring_file: str = ""
    ) -> str | None:
        if self.lang in _JVM_LANGS:
            candidates = self._type_candidates(typ, declaring_file or self.rel_path)
            return self._exact(
                self.index.find_method(file, cls, callee) for file, cls in candidates
            )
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


@dataclass(frozen=True, slots=True)
class _Context:
    """What surrounds a node: its function, its class and the names in scope."""

    caller_sym: str = ""
    class_ctx: str = ""
    recv_var: str = ""
    frames: Frames = ()
    own_fields: dict[str, Binding] | None = None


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

    def walk(self, root: Node) -> None:
        """Visit the file depth first; what a node declares is bound once its children are done."""
        visits: list[tuple[Node, _Context, bool]] = [(root, _Context(), False)]
        while visits:
            node, context, leaving = visits.pop()
            if leaving:
                self._bind_declared(node, context)
                continue
            if context.frames:
                visits.append((node, context, True))
            inner = self._enter_node(node, context)
            visits.extend((child, inner, False) for child in reversed(node.named_children))

    def _enter_node(self, node: Node, context: _Context) -> _Context:
        """Record the call *node* makes, if any; the context its children are visited in."""
        kind, frames = node.type, context.frames
        if resets_scope(node, self.lang):
            frames = ()
        if opens_scope(node, self.lang):
            frames = frames + ({},)
        class_ctx, recv_var, own_fields, frames = self._class_scope(
            node, kind, context.class_ctx, context.recv_var, context.own_fields, frames
        )
        caller_sym = self._function_scope(node, kind, class_ctx, context.caller_sym)
        frames = self._enter(node, frames, caller_sym)
        if caller_sym and kind in ("call_expression", "method_invocation"):
            self._record_call(node, caller_sym, class_ctx, recv_var, frames, own_fields)
        elif caller_sym and kind in ("object_creation_expression", "new_expression"):
            self._record_new(node, caller_sym, class_ctx)
        return _Context(caller_sym, class_ctx, recv_var, frames, own_fields)

    def _bind_declared(self, node: Node, context: _Context) -> None:
        for name, binding in self._declared(node, node.type):
            context.frames[-1][name] = self._local_fn_binding(name, binding, context.caller_sym)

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
        if self.lang == "kotlin" and kind == "function_declaration":
            parent = node.parent
            if parent is not None and parent.type not in ("source_file", "class_body"):
                ident = _first_child_of_types(node, ("simple_identifier",))
                name = _node_text(ident, self.data).strip() if ident is not None else ""
                if name:
                    frame[name] = self._local_fn_binding(name, Binding(local_fn=True), caller_sym)
        return frames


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
        if lang == "java" and nt in _JAVA_TYPES:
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
        if name and lang in _JVM_LANGS:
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
        if lang == "kotlin" and nt == "function_declaration":
            ident = _first_child_of_types(node, ("simple_identifier",))
            name = _node_text(ident, data).strip() if ident is not None else ""
            return name, class_ctx
        if lang == "java" and nt in ("method_declaration", *_JAVA_CONSTRUCTORS):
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
        if (
            target is None and self.lang == "kotlin" and not chain and callee[:1].isupper()
            and lookup(frames, callee) is None
        ):
            target = self.resolver.made_class(callee, class_ctx)  # Kotlin has no `new`
        self._add(caller_sym, target)

    def _record_new(self, node: Node, caller_sym: str, class_ctx: str) -> None:
        """`new Listener() { .. }` makes a class of its own, and `Listener` may be an interface."""
        written = _child_text_by_field(node, "type", self.data)
        if "::" not in written and _first_child_of_types(node, ("class_body",)) is None:
            name = make_binding(written, self.lang).type or ""
            self._add(caller_sym, self.resolver.made_class(name, class_ctx))

    def _add(self, caller_sym: str, target: str | None) -> None:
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
    )
    walker = _CallEdgeWalker(lang, data, rel_path, tl_lookup, method_lookup, resolver)
    walker.walk(tree.root_node)
    return walker.edges
