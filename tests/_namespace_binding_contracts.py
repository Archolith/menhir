"""E3 contracts for known View calls and scoped query/forwarding bindings.

This module checks parameter-map shape and cataloged Python binding roles, not
Cypher meaning. Phase 1 continues to check literals bound to storage roles. No
contracts are inferred for unknown methods or arbitrary DTO/widget constructors.
"""
from __future__ import annotations

import ast
from hashlib import sha256
from pathlib import PurePath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tests._namespace_assignment_census import _Scope

SCOPE_PARAMS = "tenant_scope_params"
SCOPE_NAMES = "namespace_spellings"
UNCHANGED_SCOPE = "unchanged caller namespace parameter"
MAP_CONTRACT = "literal parameter map or proven domain scope map"
EMBEDDING_OWNER_PREFIX = "episode_lifecycle_embedding"
UNCHANGED_FENCE_LIST = "unchanged caller namespaces parameter or built-in list copy"
EXPLICIT_EMBEDDING_SCOPE = "explicit episode embedding scope"
EMBEDDING_FORWARDERS = {
    # (the parameter written at the sink, its positional slot if applicable)
    "list_episodes_missing_content_embedding_falkor": ("namespace", None),
    "list_episodes_needing_reembed_falkor": ("namespaces", None),
    "reembed_scope_state_falkor": ("namespaces", 1),
}
FENCE = "reviewed fence binding (coordinated cutover deferred)"
VIEW_CALLS = {
    "self._write_version": {"namespace": UNCHANGED_SCOPE},
    "self._resolve_evidence_anchors": {"namespace": UNCHANGED_SCOPE},
    "self._replace_fact_provenance": {"namespace": UNCHANGED_SCOPE},
    "self._refresh_fact_provenance": {"namespace": UNCHANGED_SCOPE},
    "self._diagnose_refusal": {"namespace_key": FENCE},
}
QUERY_CALLS = {
    "self._execute", "self._execute_view_mutation", "self.neo4j.execute", "self.neo4j.add_step",
}
QUERY_MAP_ONLY_KEYS = frozenset({
    "namespace", "namespace_key", "group_id", "group_ids", "ns", "ns_stamped",
    "tenant_namespaces", "guard_fence_keys",
})


class BindingContracts:
    """Track only single-definition local maps that never escape known map uses."""

    def __init__(self, scope: _Scope, nodes: list[ast.AST]) -> None:
        self.scope = scope
        self.embedding_owner = PurePath(scope.visitor.path).name.startswith(EMBEDDING_OWNER_PREFIX)
        self.locals: dict[str, ast.expr] = {}
        self.loads: dict[str, list[ast.Name]] = {}
        self.references: dict[str, set[ast.stmt]] = {}
        # Include nested loads and captures as possible escapes, conservatively.
        for child in (n for stmt in scope.body for n in ast.walk(stmt)):
            if isinstance(child, ast.Name):
                names = (child.id,)
                if isinstance(child.ctx, ast.Load):
                    self.loads.setdefault(child.id, []).append(child)
            elif isinstance(child, (ast.Global, ast.Nonlocal)):
                names = tuple(child.names)
            else:
                continue
            if (statement := self._statement_for(child)) is not None:
                for name in names:
                    self.references.setdefault(name, set()).add(statement)
        # No direct membership needed at a forward use: register a name only as
        # its top-level assignment is reached by the Phase 1 traversal.
        self.scope_nodes = frozenset(nodes)

    def remember(self, name: str, expression: ast.expr) -> None:
        if name in self.scope.provable and all(self._is_map_use(load) for load in self.loads.get(name, ())):
            self.locals[name] = expression

    def _is_map_use(self, load: ast.Name) -> bool:
        """A load must be a read-only expansion or direct recognized query parameter."""
        if load not in self.scope_nodes:
            return False
        parents = self.scope.visitor.parents
        parent = parents.get(load)
        if isinstance(parent, ast.Dict):
            return any(key is None and value is load for key, value in zip(parent.keys, parent.values, strict=True))
        if isinstance(parent, ast.Call):
            if ast.unparse(parent.func) in QUERY_CALLS:
                return len(parent.args) > 1 and parent.args[1] is load
            return self._builtin_dict(parent) and parent.args == [load]
        if isinstance(parent, ast.keyword):
            call = parents[parent]
            if isinstance(call, ast.Call):
                if ast.unparse(call.func) in QUERY_CALLS:
                    return parent.arg in ("params", None)
                return parent.arg is None and self._builtin_dict(call)
        return False

    def _is_builtin(self, call: ast.Call, name: str) -> bool:
        return (
            isinstance(call.func, ast.Name) and call.func.id == name
            and name not in self.scope.symbols and "*" not in self.scope.symbols
        )

    def _builtin_dict(self, call: ast.Call) -> bool:
        return self._is_builtin(call, "dict")

    def _literal_entries(self, value: ast.expr) -> list[tuple[str | None, ast.expr]] | None:
        if isinstance(value, ast.Dict):
            if not all(key is None or isinstance(key, ast.Constant) and isinstance(key.value, str)
                       for key in value.keys):
                return None
            return [(key.value if isinstance(key, ast.Constant) else None, val)
                    for key, val in zip(value.keys, value.values, strict=True)]
        if isinstance(value, ast.Call) and self._builtin_dict(value) and len(value.args) <= 1:
            return [(None, arg) for arg in value.args] + [(kw.arg, kw.value) for kw in value.keywords]
        return None

    def _check_map(
        self, value: ast.expr, origin_site: ast.AST, label: str, context: str, *,
        envelope: bool = False, allow_absent: bool = False, seen: frozenset[str] = frozenset(),
    ) -> None:
        if allow_absent and not envelope and isinstance(value, ast.Constant) and value.value is None:
            return
        if isinstance(value, ast.Name) and value.id in self.locals and value.id not in seen:
            self._check_map(self.locals[value.id], origin_site, label, context,
                            envelope=envelope, allow_absent=allow_absent, seen=seen | {value.id})
            return
        origin = self.scope.origin(value)
        if (not envelope and isinstance(value, ast.Call) and origin.role == SCOPE_PARAMS
                and not (origin.callable or origin.module)):
            if self.embedding_owner:
                self._embedding_scope_producer(value, origin_site, label, context)
            return
        entries = self._literal_entries(value)
        if entries is None:
            context = self._with_producer_context(value, context)
            self.scope.check(origin_site, label, value, MAP_CONTRACT, context=context)
            return
        for key, expr in entries:
            if key is None:
                self._check_map(expr, origin_site, f"{label} **", context,
                                envelope=envelope, allow_absent=allow_absent if envelope else False, seen=seen)
            elif key == "params" and envelope:
                self._check_map(expr, origin_site, f"{label} params", context, allow_absent=allow_absent, seen=seen)
            elif envelope and self._map_only_key(key):
                self.scope.check(origin_site, f"{label} unexpected {key}", expr, "use params map", context=context)
            elif not envelope and self.embedding_owner:
                if key == "namespaces":
                    self._embedding_scope(origin_site, f"{label} {key}", expr, key, context)
                elif key == "tenant_namespaces":
                    self.scope.check(origin_site, f"{label} {key}", expr,
                                     "use tenant_scope_params for episode embedding", context=context)

    def _map_only_key(self, key: str) -> bool:
        return key in QUERY_MAP_ONLY_KEYS or (self.embedding_owner and key == "namespaces")

    def _embedding_scope_producer(self, call: ast.Call, node: ast.AST, label: str, context: str) -> None:
        if len(call.args) == 1 and not call.keywords:
            value = call.args[0]
        elif not call.args and len(call.keywords) == 1 and call.keywords[0].arg == "namespace":
            value = call.keywords[0].value
        else:
            value = call  # An opaque argument list cannot prove the caller's scope.
        self._embedding_scope(node, f"{label} tenant_scope_params namespace", value, "namespace", context)

    def _embedding_scope(self, node: ast.AST, label: str, value: ast.expr, key: str, context: str) -> None:
        source = value
        if (key == "namespaces" and isinstance(value, ast.Call) and self._is_builtin(value, "list")
                and len(value.args) == 1 and not value.keywords):
            source = value.args[0]
        if self.scope.origin(source).trace == f"parameter {key}":
            # Binding forms such as unpacking and loop/with targets count as
            # another definition even if there is no simple assignment trace.
            if key in self.scope.provable:
                return
            context = f"{context}; caller parameter has another possible binding"
        role = UNCHANGED_FENCE_LIST if key == "namespaces" else UNCHANGED_SCOPE
        self.scope.check(node, label, value, role, context=context)

    def _embedding_handoff(self, node: ast.Call, name: str) -> None:
        key, slot = EMBEDDING_FORWARDERS[name]
        context = self._context(node)
        has_binding = False
        if slot is not None:
            arg = next((arg for arg in node.args[:slot + 1] if isinstance(arg, ast.Starred)), None)
            if arg is None and len(node.args) > slot:
                arg = node.args[slot]
            if arg is not None:
                has_binding = True
                self._embedding_scope(node, f"{name} positional {key}", arg, key, context)
        for kw in node.keywords:
            if kw.arg is None:
                has_binding = True  # The opaque binding is diagnosed below.
                self.scope.check(kw, f"{name} keyword **", kw.value, EXPLICIT_EMBEDDING_SCOPE, context=context)
            elif kw.arg == key:
                has_binding = True
                self._embedding_scope(kw, f"{name} keyword {key}", kw.value, key, context)
        if not has_binding:
            self.scope.check(node, f"{name} missing {key}", node, EXPLICIT_EMBEDDING_SCOPE, context=context)

    def _with_producer_context(self, value: ast.expr, context: str) -> str:
        # Grandfathering one known mutation or escape of an opaque producer must
        # not silently include new edits to that same local mapping.
        name = value.value if isinstance(value, ast.Starred) else value
        if not isinstance(name, ast.Name):
            return context
        candidates = self.references.get(name.id, ())
        material = "\n".join(
            self._statement_context(stmt) for stmt in sorted(candidates, key=lambda stmt: (stmt.lineno, stmt.col_offset))
        )
        digest = sha256(material.encode("utf-8")).hexdigest()
        return f"{context}; map uses sha256:{digest}"

    def _statement_for(self, node: ast.AST) -> ast.stmt | None:
        parents = self.scope.visitor.parents
        while not isinstance(node, ast.stmt) and node in parents:
            node = parents[node]
        return node if isinstance(node, ast.stmt) else None

    def _statement_context(self, node: ast.stmt) -> str:
        """Fingerprint a visible use and its enclosing branch, not its neighbors."""
        fragments = [ast.unparse(node)]
        child: ast.AST = node
        parents = self.scope.visitor.parents
        while (parent := parents.get(child)) is not None:
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if parent.body is self.scope.body:
                    break
                fragments.append(f"{type(parent).__name__} {parent.name}")
            elif isinstance(parent, (ast.If, ast.While)):
                fragments.append(f"{type(parent).__name__} {ast.unparse(parent.test)}: {child in parent.body}")
            elif isinstance(parent, (ast.For, ast.AsyncFor)):
                fragments.append(f"{type(parent).__name__} {ast.unparse(parent.target)} in "
                                 f"{ast.unparse(parent.iter)}: {child in parent.body}")
            elif isinstance(parent, (ast.With, ast.AsyncWith)):
                fragments.append(f"{type(parent).__name__} {', '.join(map(ast.unparse, parent.items))}")
            elif isinstance(parent, (ast.Try, ast.TryStar)):
                fragments.append(next(
                    field for field in ("body", "handlers", "orelse", "finalbody") if child in getattr(parent, field)
                ))
            elif isinstance(parent, ast.ExceptHandler):
                fragments.append(f"except {ast.unparse(parent.type) if parent.type else '*'} as {parent.name}")
            elif isinstance(parent, ast.match_case):
                guard = ast.unparse(parent.guard) if parent.guard is not None else ""
                fragments.append(f"case {ast.unparse(parent.pattern)} if {guard}")
            elif isinstance(parent, ast.Match):
                fragments.append(f"match {ast.unparse(parent.subject)}")
            child = parent
        return "\n".join(reversed(fragments))

    def inspect(self, node: ast.Call) -> None:
        name = ast.unparse(node.func)
        if name in VIEW_CALLS:
            self._view_keywords(node, name)
        if name in QUERY_CALLS:
            self._query_arguments(node, name)
        if self.embedding_owner and name in EMBEDDING_FORWARDERS:
            self._embedding_handoff(node, name)

    def _view_keywords(self, node: ast.Call, name: str) -> None:
        context = self._context(node)
        for kw in node.keywords:
            if kw.arg is None:
                self.scope.check(kw, f"{name} keyword **", kw.value, "explicit View keywords", context=context)
                continue
            if (role := VIEW_CALLS[name].get(kw.arg)) is None:
                continue
            origin = self.scope.origin(kw.value)
            if role == UNCHANGED_SCOPE and origin.trace == "parameter namespace":
                continue
            self.scope.check(kw, f"{name} keyword {kw.arg}", kw.value, role,
                             context=self._with_producer_context(kw.value, context))

    def _query_arguments(self, node: ast.Call, name: str) -> None:
        context = self._context(node)
        allow_absent = name != "self._execute_view_mutation"
        # A splat in the query slot can also supply the parameter map, even
        # when there is only one syntactic argument. Do not infer its length.
        if node.args and isinstance(node.args[0], ast.Starred):
            self._check_map(node.args[0], node, f"{name} positional params", context)
        elif len(node.args) > 1:
            self._check_map(node.args[1], node, f"{name} positional params", context, allow_absent=allow_absent)
        for kw in node.keywords:
            if kw.arg == "params":
                self._check_map(kw.value, kw, f"{name} keyword params", context, allow_absent=allow_absent)
            elif kw.arg is None:
                self._check_map(kw.value, kw, f"{name} keyword **", context, envelope=True, allow_absent=allow_absent)
            elif self._map_only_key(kw.arg):
                self.scope.check(kw, f"{name} unexpected keyword {kw.arg}", kw.value, "use params map", context=context)

    @staticmethod
    def _context(node: ast.Call) -> str:
        digest = sha256(ast.unparse(node).encode("utf-8")).hexdigest()
        return f"call syntax sha256:{digest}"
