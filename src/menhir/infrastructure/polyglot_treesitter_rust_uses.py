"""Leftover Rust `use` resolution and own-`fn`/`use` conflicts for call edges.

Part of menhir.infrastructure.polyglot_treesitter; the Rust import binder and the Rust call
resolver use it to bind `use` leaves independently of statement order and to pick a module's own
function over a `use` of the same name.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tree_sitter import Node, Tree

    from menhir.infrastructure.polyglot_treesitter_bindings import ImportTarget

Scope = tuple[str, ...]

OWN_FN = "own-fn"
CFG_HIDDEN = "cfg-hidden"
_BEFORE_ITEM = frozenset({"attribute_item", "line_comment", "block_comment"})


@dataclass(frozen=True)
class PendingLeaf:
    """A `use` leaf whose leading segment was not bound when its statement was read."""

    scope: Scope
    segments: tuple[str, ...]
    local: str
    is_glob: bool = False


@dataclass(frozen=True)
class ModulePath:
    """The module file a path names and the item segments left inside it."""

    file: str
    items: tuple[str, ...]


def resolve_through_bindings(
    pending: PendingLeaf,
    targets: set[ImportTarget],
    resolve_module: Callable[[str, tuple[str, ...]], ModulePath | None],
) -> ModulePath | None:
    """The single module path *pending* names through what its first segment is bound to.

    A first segment bound to anything external, or several module files giving different paths,
    leave the leaf unresolved: no edge is better than a wrong one.
    """
    if not targets or any(not target.file for target in targets):
        return None
    module_files = {target.file for target in targets if not target.name}
    if not module_files:
        return None
    rest = pending.segments[1:]
    resolved = {
        path
        for file in module_files
        if (path := resolve_module(file, rest)) is not None
    }
    if len(resolved) != 1:
        return None
    return resolved.pop()


def resolve_leftovers(
    leftovers: Sequence[PendingLeaf],
    resolve: Callable[[PendingLeaf], ModulePath | None],
    apply: Callable[[PendingLeaf, ModulePath], None],
) -> list[PendingLeaf]:
    """Resolve leftover leaves through the names bound so far, until nothing changes.

    A leaf waits while another unresolved leaf may still bind its first segment: with one of two
    `#[cfg]` aliases bound, that segment would name one module where it is ambiguous. Returns the
    leaves that never resolved.
    """
    remaining = list(leftovers)
    while remaining:
        unmoved: list[PendingLeaf] = []
        by_local: dict[str, list[PendingLeaf]] = {}
        for pending in remaining:
            by_local.setdefault(pending.local, []).append(pending)
        for pending in remaining:
            path = None if _waits(pending, by_local) else resolve(pending)
            if path is None:
                unmoved.append(pending)
            else:
                apply(pending, path)
        if len(unmoved) == len(remaining):
            break
        remaining = unmoved
    return remaining


def _waits(pending: PendingLeaf, by_local: dict[str, list[PendingLeaf]]) -> bool:
    """Whether another unresolved leaf visible from *pending* binds its first segment."""
    return any(
        other is not pending and pending.scope[: len(other.scope)] == other.scope
        for other in by_local.get(pending.segments[0], ())
    )


@dataclass(frozen=True)
class ModuleItems:
    """One module body's own `fn` and `use` names, the `#[cfg(...)]`-gated ones held apart."""

    fns: frozenset[str] = frozenset()
    gated_fns: frozenset[str] = frozenset()
    uses: frozenset[str] = frozenset()
    gated_uses: frozenset[str] = frozenset()

    def own_fn_verdict(self, name: str) -> str | None:
        """`OWN_FN` for an ungated `fn`/`use` name pair, `CFG_HIDDEN` when either is gated."""
        if name not in self.fns or name not in self.uses:
            return None
        if name in self.gated_fns or name in self.gated_uses:
            return CFG_HIDDEN
        return OWN_FN


@dataclass(frozen=True)
class RustModuleItems:
    """Every module body of one Rust file, keyed by that body's scope."""

    bodies: dict[Scope, ModuleItems] = field(default_factory=dict)

    def own_fn_verdict(self, scope: Scope, name: str) -> str | None:
        """The verdict of the innermost module body enclosing *scope*, or ``None``."""
        enclosing = [body for body in self.bodies if scope[: len(body)] == body]
        if not enclosing:
            return None
        return self.bodies[max(enclosing, key=len)].own_fn_verdict(name)


@dataclass
class _BodyFacts:
    """One module body's item names under construction, each with whether it is gated."""

    fns: dict[str, bool] = field(default_factory=dict)
    uses: dict[str, bool] = field(default_factory=dict)

    def add_fn(self, name: str, gated: bool) -> None:
        self.fns[name] = self.fns.get(name, False) or gated

    def add_use(self, name: str, gated: bool) -> None:
        self.uses[name] = self.uses.get(name, False) or gated

    def items(self) -> ModuleItems:
        return ModuleItems(
            fns=frozenset(self.fns),
            gated_fns=frozenset(n for n, gated in self.fns.items() if gated),
            uses=frozenset(self.uses),
            gated_uses=frozenset(n for n, gated in self.uses.items() if gated),
        )


def rust_module_items(
    tree: Tree,
    data: bytes,
    scope_of: Callable[[Node], Scope],
    use_locals: Callable[[Node, bytes], tuple[str, ...]],
) -> RustModuleItems:
    """Collect each module body's own `fn` and `use` names, marking `#[cfg(...)]` items.

    *scope_of* gives the scope tuple a node sits in and *use_locals* the names a
    `use_declaration` binds; both come from the Rust binder.
    """
    facts: dict[Scope, _BodyFacts] = {}
    stack: list[Node] = [tree.root_node]
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        if not _in_module_body(node) or node.type not in ("function_item", "use_declaration"):
            continue
        names = _declared_names(node, data, use_locals)
        if not names:
            continue
        body = facts.setdefault(scope_of(node), _BodyFacts())
        gated = _is_cfg_gated(node, data)
        add = body.add_fn if node.type == "function_item" else body.add_use
        for name in names:
            add(name, gated)
    return RustModuleItems({scope: body.items() for scope, body in facts.items()})


def _in_module_body(node: Node) -> bool:
    """Whether *node* is an item of a module body, not of a block or another item's body."""
    parent = node.parent
    if parent is None:
        return False
    if parent.type == "source_file":
        return True
    return (
        parent.type == "declaration_list"
        and parent.parent is not None
        and parent.parent.type == "mod_item"
    )


def _declared_names(
    node: Node, data: bytes, use_locals: Callable[[Node, bytes], tuple[str, ...]]
) -> tuple[str, ...]:
    """The names one module-level item declares: a `fn` name or a `use`'s locals."""
    if node.type != "function_item":
        return use_locals(node, data)
    name_node = node.child_by_field_name("name")
    if name_node is None:
        return ()
    return (_clean_name(_text(name_node, data)),)


def _is_cfg_gated(node: Node, data: bytes) -> bool:
    """Whether a `#[cfg(...)]` attribute stands before *node*, comments between them skipped."""
    sibling = node.prev_sibling
    while sibling is not None and sibling.type in _BEFORE_ITEM:
        if sibling.type == "attribute_item" and _is_cfg_attribute(_text(sibling, data)):
            return True
        sibling = sibling.prev_sibling
    return False


def _is_cfg_attribute(text: str) -> bool:
    """Whether an attribute's text is a `#[cfg(...)]` rather than another attribute."""
    body = text.strip()
    if not body.startswith("#["):
        return False
    inner = body[2:].lstrip()
    return inner.split("(", 1)[0].split("]", 1)[0].strip() == "cfg"


def _text(node: Node, data: bytes) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _clean_name(raw: str) -> str:
    text = raw.strip()
    return text.removeprefix("r#")
