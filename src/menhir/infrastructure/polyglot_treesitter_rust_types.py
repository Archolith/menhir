"""Rust written type paths and their resolution through a file's module bindings.

Part of menhir.infrastructure.polyglot_treesitter; the Rust scope bindings and call
resolver use it so a type written with a module path keeps that path and is never
resolved by its last segment alone.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import TYPE_CHECKING

from menhir.infrastructure.polyglot_treesitter_rust_uses import ModulePath
from menhir.infrastructure.polyglot_treesitter_type_text import is_one_group, split_top_level

if TYPE_CHECKING:
    from menhir.infrastructure.polyglot_treesitter_bindings import FileImports

_TYPE_PATH = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*")
_TYPE_QUALIFIERS = frozenset({"const", "mut", "dyn", "impl", "struct", "class", "volatile"})
_PLAIN_FIELD_TYPE = re.compile(
    r"^(?:&\s*(?:'[A-Za-z_][A-Za-z0-9_]*(?:\s+mut\s+|\s+|(?=&))|mut\s+)?)*"
    r"([A-Za-z_][A-Za-z0-9_]*)$"
)

_REFERENCE = re.compile(r"^(?:&|\*const\b|\*mut\b|mut\b|'[A-Za-z_]\w*|\s)*")
#: Each pair of parentheses around a type rereads the text; a type nested deeper names nothing.
_MAX_TYPE_PARENTHESES = 16


def rust_type_path(written: str) -> str:
    """The type path a written Rust type names, module segments kept.

    `&config::Config` -> `config::Config`, `&mut crate::a::A` -> `crate::a::A`: a lifetime
    or a generic argument is not the type. A type written without a path stays its name. A slice,
    an array, a tuple or a `<T as Trait>::Out` path names nothing.
    """
    text = _REFERENCE.sub("", written.strip(), count=1)
    depth = 0
    while is_one_group(text, "("):
        depth += 1
        if depth > _MAX_TYPE_PARENTHESES:
            return ""
        text = _REFERENCE.sub("", text[1:-1].strip(), count=1)
        if len(split_top_level(text, ",")) > 1:
            return ""
    if text.startswith(("[", "<")):
        return ""
    for match in _TYPE_PATH.finditer(text):
        name = match.group(0)
        if name in _TYPE_QUALIFIERS or (match.start() and text[match.start() - 1] == "'"):
            continue
        return name
    return ""


def resolve_rust_type_path(
    typ: str,
    resolve_path: Callable[[tuple[str, ...]], ModulePath | None],
    is_enum: Callable[[str, str], bool],
) -> ModulePath | None:
    """The module file and type name a module-qualified Rust type path names, else None.

    The whole path is resolved as a module path inside the current file by *resolve_path*:
    a path naming an external crate, or one no `use` binding or child module leads to,
    stays unresolved rather than matching a type of the same name. A resolved path of two
    items is an enum variant (`Msg::Move`) only when its first item is an enum of the file.
    """
    segments = tuple(part for part in typ.split("::") if part)
    if len(segments) < 2:
        return None
    resolved = resolve_path(segments)
    if resolved is None:
        return None
    if len(resolved.items) == 1:
        return resolved
    if len(resolved.items) == 2 and is_enum(resolved.file, resolved.items[0]):
        return ModulePath(resolved.file, resolved.items[:1])
    return None


def _plain_rust_type_name(written: str) -> str:
    """The unqualified type name a plain written field type is, else `""`.

    A reference to a plain type (`&'a mut B`) names that type; a module path, generic
    type or any other compound type is not told here.
    """
    match = _PLAIN_FIELD_TYPE.match(written.strip())
    return match.group(1) if match is not None else ""


def resolve_rust_field_type(
    written: str,
    file: str,
    bound: FileImports | None,
    declared: set[str] | frozenset[str],
) -> tuple[str, str] | None:
    """The `(file, type name)` a struct field's written type names in its struct's file.

    Only a plain unqualified type is told: a module path, generic or compound type is
    not. The name resolves through the declaring file's own `use` bindings in *bound*,
    else to a type *declared* in *file*; an external, module-shaped or ambiguous target,
    or a name neither bound nor declared there, resolves nothing.
    """
    name = _plain_rust_type_name(written)
    if not name:
        return None
    targets = bound.targets((), name) if bound is not None else set()
    if targets:
        resolved = {
            (target.file, target.name)
            for target in targets
            if target.file and target.name and not target.owner
        }
        if len(targets) != 1 or len(resolved) != 1:
            return None
        return next(iter(resolved))
    if name not in declared:
        return None
    return (file, name)
