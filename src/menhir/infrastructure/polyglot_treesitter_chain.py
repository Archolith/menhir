"""One-field member chains (`a.b.m()`) for the non-Rust polyglot call resolver.

Part of menhir.infrastructure.polyglot_treesitter. A chain of length two resolves only
when the root's written type names one class and that class declares the field, which
names one method through the field's written type. Longer chains are not guessed.
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING

from menhir.infrastructure.polyglot_treesitter_bindings import FileImports, ImportTarget
from menhir.infrastructure.polyglot_treesitter_core import (
    _C_CPP_LANGS,
    _JVM_LANGS,
    _TS_JS_LANGS,
)
from menhir.infrastructure.polyglot_treesitter_resolve import HIDDEN
from menhir.infrastructure.polyglot_treesitter_scope import (
    Binding,
    Frames,
    lookup,
    make_binding,
)

if TYPE_CHECKING:
    from menhir.infrastructure.polyglot_treesitter_resolve import PolyglotSymbolIndex


class MemberChainMixin:
    """The one-field member chain rule shared by the non-Rust `_CallResolver`."""

    lang: str
    rel_path: str
    file_imports: FileImports
    index: PolyglotSymbolIndex
    imported: tuple[str, ...]
    file_types: dict[str, str]

    if TYPE_CHECKING:
        def _binding_method(self, binding: Binding, callee: str, op: str) -> str | None:
            """The method a bound receiver names; the full resolver implements this."""
            ...

        def _method_of_type(
            self, typ: str, callee: str, declaring_file: str = ""
        ) -> str | None:
            """The method of a written type name; the full resolver implements this."""
            ...

        def _exact(self, paths: Iterable[str]) -> str | None:
            """The one distinct path across targets; the full resolver implements this."""
            ...

    def _member_chain(
        self,
        callee: str,
        chain: list[str],
        op: str,
        class_ctx: str,
        recv_var: str,
        frames: Frames,
        own_fields: dict[str, Binding] | None,
    ) -> str | None:
        """`this.x.m()`/`recv.x.m()` read own fields; `a.b.m()` reads one declared field.

        Java/Kotlin/TS dotted qualifiers name a type only when their root is not a value;
        a longer chain is never guessed; C/C++ keeps the `a::B::f()` qualified rule.
        """
        if self.lang in _C_CPP_LANGS and op == "::":
            return self._last_segment(callee, chain[-1])
        if (
            (self.lang in _JVM_LANGS or self.lang in _TS_JS_LANGS)
            and len(chain) >= 2
            and not self._chain_root_is_value(chain[0], recv_var, frames)
        ):
            return self._type_chain_method(callee, chain)
        if len(chain) != 2:
            return None
        return self._field_step(callee, chain[0], chain[1], op, recv_var, frames, own_fields)

    def _chain_root_is_value(self, owner: str, recv_var: str, frames: Frames) -> bool:
        """Whether *owner* names a local, field or receiver rather than a type/package."""
        if owner == "this" or (recv_var and owner == recv_var):
            return True
        return lookup(frames, owner) is not None or owner in self.file_types

    def _type_chain_method(self, callee: str, chain: list[str]) -> str | None:
        """The method a fully qualified type chain names, else None."""
        candidates = self._type_candidates(".".join(chain), self.rel_path)
        return self._exact(
            self.index.find_method(file, cls, callee) for file, cls in candidates
        )

    def _type_candidates(self, typ: str, from_file: str) -> list[tuple[str, str]]:
        """`(declaring file, class name)` this written type names by full name."""
        if self.lang in _JVM_LANGS:
            return self._jvm_type_candidates(typ, from_file)
        if self.lang in _TS_JS_LANGS:
            return self._ts_dotted_candidates(typ, from_file)
        return []

    def _jvm_type_candidates(self, typ: str, from_file: str) -> list[tuple[str, str]]:
        """Java/Kotlin: package-qualified class, or `Outer.Inner` in the same file."""
        segments = [part for part in typ.split(".") if part]
        if not segments:
            return []
        if len(segments) == 1:
            return self._jvm_simple_candidates(segments[0], from_file)
        found = self._jvm_package_candidates(segments)
        if found:
            return found
        inner = segments[-1]
        outers = self._jvm_type_candidates(".".join(segments[:-1]), from_file)
        return [(file, inner) for file, _cls in outers if self._type_declares(file, inner)]

    def _jvm_simple_candidates(self, name: str, from_file: str) -> list[tuple[str, str]]:
        """A simple JVM type: explicit import, own file, same package, else star import."""
        imports = self._imports_of(from_file)
        targets = imports.targets((), name)
        if targets:
            if any(not target.file for target in targets):
                return []  # outside the repository: a candidate of its own, never this class
            return [
                (target.file, target.name or name)
                for target in targets
                if target.file and self._type_declares(target.file, target.name or name)
            ]
        if self._type_declares(from_file, name):
            return [(from_file, name)]
        same_package = [
            (file, name)
            for file in self._jvm_package_type_files(imports.package, name)
            if file != from_file
        ]
        if same_package:
            return same_package
        return [
            (file, name)
            for file in sorted(imports.open_in(()))
            if self._jvm_declares_top_level(file, name)
        ]

    def _jvm_package_type_files(self, package: str, name: str) -> list[str]:
        """The files whose top level declares the type *name* in *package*."""
        if not package:
            return []
        return list(self.index.jvm_types.get(package, {}).get(name, ()))

    def _jvm_declares_top_level(self, file: str, name: str) -> bool:
        """Whether *file*'s own top level declares a JVM type named *name*."""
        imports = self.index.file_imports.get(file)
        if imports is None and file == self.rel_path:
            imports = self.file_imports
        return imports is not None and name in imports.top_level_types

    def _jvm_package_files(self, package: str) -> list[str]:
        """The Java and Kotlin files declaring *package*."""
        if not package:
            return []
        files = self.index.package_files.get(("java", package), []) + self.index.package_files.get(
            ("kotlin", package), []
        )
        return list(dict.fromkeys(files))

    def _jvm_package_candidates(self, segments: list[str]) -> list[tuple[str, str]]:
        """`package.Class` or `package.Outer.Inner`: all class parts declared in one file."""
        out: list[tuple[str, str]] = []
        for cut in range(1, len(segments)):
            package = ".".join(segments[:cut])
            classes = segments[cut:]
            for file in self._jvm_package_files(package):
                if all(self._type_declares(file, name) for name in classes):
                    out.append((file, classes[-1]))
        return list(dict.fromkeys(out))

    def _ts_dotted_candidates(self, typ: str, from_file: str) -> list[tuple[str, str]]:
        """TS `ns.Type`: only when `ns` is an import binding, then look Type up there."""
        qualifier, _, name = typ.partition(".")
        if not qualifier or not name:
            return []
        targets = self._imports_of(from_file).targets((), qualifier)
        if any(not target.file for target in targets):
            return []  # outside the repository: a candidate of its own, never this class
        return [
            (target.file, name)
            for target in targets
            if target.file and self._type_declares(target.file, name)
        ]

    def _type_declares(self, file: str, name: str) -> bool:
        """Whether *file* declares a class named *name*, nested classes included."""
        if name in self.index.jvm_declared.get(file, ()):
            return True
        imports = self.index.file_imports.get(file)
        if imports is None and file == self.rel_path:
            imports = self.file_imports
        return imports is not None and name in imports.class_fields

    def _field_step(
        self,
        callee: str,
        owner: str,
        field: str,
        op: str,
        recv_var: str,
        frames: Frames,
        own_fields: dict[str, Binding] | None,
    ) -> str | None:
        """The method a field names: own fields for `this`/`recv`, else `owner`'s type's."""
        if owner == "this" or (recv_var and owner == recv_var and lookup(frames, owner) is None):
            binding = own_fields.get(field) if own_fields else None
            if binding is None:
                return None
            return self._binding_method(binding, callee, op)
        root = self._root_type(owner, frames)
        if root is None:
            return None
        typ, root_file = root
        declared = self._type_fields(typ, root_file)
        if declared is None:
            return None
        fields, declaring_file = declared
        written = fields.get(field)
        if not written:
            return None
        binding = make_binding(written, self.lang)
        if self.lang not in _C_CPP_LANGS:
            binding = replace(binding, file=declaring_file)
        return self._binding_method(binding, callee, op)

    def _root_type(self, owner: str, frames: Frames) -> tuple[str, str] | None:
        """`(written type, declaring file)` of the root binding, else None.

        A binding with import targets, a smart-pointer (pointee) root, an unknown type
        or an unbound name resolves nothing.
        """
        binding = lookup(frames, owner)
        if binding is not None:
            if binding.targets or binding.pointee or not binding.type:
                return None
            return binding.type, binding.file or self.rel_path
        typ = self.file_types.get(owner, "")
        if not typ:
            return None
        return typ, self.rel_path

    def _type_fields(self, typ: str, root_file: str) -> tuple[dict[str, str], str] | None:
        """`(fields, declaring file)` of the one class `typ` names, else None."""
        if self.lang in _JVM_LANGS or (self.lang in _TS_JS_LANGS and "." in typ):
            found = [
                (fields, file)
                for file, cls in self._type_candidates(typ, root_file)
                if (fields := self._class_fields(file, cls)) is not None
            ]
            return _one_file(found)
        qualifier, name = ("", typ)
        if self.lang == "go" and "." in typ:
            qualifier, name = typ.rsplit(".", 1)
        imports = self._imports_of(root_file)
        targets = imports.targets((), qualifier or name)
        if targets:
            found = [
                (fields, target.file)
                for target in targets
                if (fields := self._class_fields(target.file, target.name or name)) is not None
            ]
            return _one_file(found)
        if qualifier:
            return None
        found = [
            (fields, file)
            for file in self._candidate_files(root_file)
            if (fields := self._class_fields(file, name)) is not None
        ]
        return _one_file(found)

    def _candidate_files(self, root_file: str) -> list[str]:
        """The files that may declare an unqualified type written in *root_file*."""
        if self.lang == "go":
            files = [root_file, *self._go_package_files(root_file)]
        else:
            files = [root_file, *self.imported]
        return list(dict.fromkeys(files))

    def _go_package_files(self, file: str) -> list[str]:
        """The files of *file*'s declared Go package."""
        imports = self._imports_of(file)
        if not imports.package:
            return []
        key = ("go", os.path.dirname(file), imports.package)
        return list(self.index.package_files.get(key, ()))

    def _imports_of(self, file: str) -> FileImports:
        """The imports of *file*, this file's own when no table is indexed."""
        imports = self.index.file_imports.get(file)
        return imports if imports is not None else self.file_imports

    def _class_fields(self, file: str, name: str) -> dict[str, str] | None:
        """The class field table *name* declares in *file*, else None."""
        imports = self.index.file_imports.get(file)
        if imports is None and file == self.rel_path:
            imports = self.file_imports
        if imports is None:
            return None
        return imports.class_fields.get(self.index.defined_name(file, name))

    def _exported_value_method(self, target: ImportTarget, callee: str) -> str:
        """The method an imported TS/JS value names through its class, `""` when it is no typed value.

        The class is read where the value is declared; one not found there stays HIDDEN.
        """
        imports = self._imports_of(target.file)
        typ = imports.exported_values.get(target.name, "")
        if not typ:
            return ""
        if "." in typ:
            candidates = self._type_candidates(typ, target.file)
        elif targets := imports.targets((), typ):
            candidates = [(found.file, found.name or typ) for found in targets]
        else:
            candidates = [(target.file, typ)]
        paths = (self.index.find_method(file, cls, callee) if file else HIDDEN for file, cls in candidates)
        return self._exact(paths) or HIDDEN

    def _last_segment(self, callee: str, last: str) -> str | None:
        """The C/C++ `a::B::f()` rule: the last segment itself is the type."""
        return self._method_of_type(last, callee)


_RECEIVER_SEPARATORS = ("::", "->", ".")


def split_receivers(text: str) -> list[str]:
    """The receiver chain of *text*: `a.b.c` names `a`, `b`, `c`.

    A quoted string stays one receiver: `require('./m').foo` is `require('./m')` and `foo`, so the
    specifier's dots are never read as separators.
    """
    parts: list[str] = []
    start, index, quote = 0, 0, ""
    while index < len(text):
        char = text[index]
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"`":
            quote = char
        else:
            sep = next((s for s in _RECEIVER_SEPARATORS if text.startswith(s, index)), "")
            if sep:
                parts.append(text[start:index])
                index += len(sep)
                start = index
                continue
        index += 1
    parts.append(text[start:])
    return [part.strip() for part in parts if part.strip()]


def _one_file(
    found: list[tuple[dict[str, str], str]]
) -> tuple[dict[str, str], str] | None:
    """Fields of exactly one declaring file; several or none resolve nothing."""
    return found[0] if len(found) == 1 else None
