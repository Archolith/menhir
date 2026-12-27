"""Conservative, test-only namespace binding census for E3 Phase 1.

Only literal Python binding sites in the selected repository modules are covered.
A name is trusted only if it comes from one unconditional, preceding definition in
its lexical scope, with no other bindings. This intentionally is not a CFG or
interprocedural analyzer: uncertain values receive a diagnostic, not a proof.
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256

from tests._namespace_binding_contracts import BindingContracts, SCOPE_NAMES, SCOPE_PARAMS

DOMAIN = "menhir.domain.namespace"
LOGICAL = "normalize_namespace"
STAMP = "stamped_namespace"
PARTITION = "namespace_to_group_id"
PARTITIONS = "namespace_to_group_ids"
FENCE = "reviewed fence binding (coordinated cutover deferred)"
HELPERS = frozenset({LOGICAL, STAMP, PARTITION, PARTITIONS, SCOPE_NAMES, SCOPE_PARAMS})
# In the View write repository, $ns is a group binding, and $ns_stamped a property.
MAP_KEYS = {
    "namespace": STAMP,
    "ns_stamped": STAMP,
    "group_id": PARTITION,
    "ns": PARTITION,
    # No helper approval for new fence bindings: the existing logical lock must
    # not split before the coordinated change. Exact legacy sites are recorded.
    "namespace_key": FENCE,
    "guard_fence_keys": FENCE,
    "group_ids": PARTITIONS,
}
LOCAL_KEYS = {"namespace": LOGICAL, "group_id": PARTITION}
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPES = (*FUNCTIONS, ast.ClassDef, ast.Lambda)
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


@dataclass(frozen=True)
class Finding:
    path: str
    scope: str
    line: int
    target: str
    expression: str
    origin: str
    expected: str
    context: str = ""

    @property
    def key(self) -> tuple[str, str, str, str, str, str, str]:
        # Line offsets are for humans, not stable exemption identifiers.
        return self.path, self.scope, self.target, self.expression, self.origin, self.expected, self.context

    def description(self) -> str:
        return (
            f"{self.path}:{self.line} [{self.scope}] {self.target} = {self.expression} "
            f"(origin: {self.origin}; expected {self.expected}) {self.context}"
        )


@dataclass(frozen=True)
class Origin:
    role: str = ""
    trace: str = "unverified"
    module: bool = False
    callable: bool = False


UNKNOWN = Origin()


def _nodes(
    body: list[ast.AST] | list[ast.stmt], *, descend_comprehensions: bool = False,
) -> Iterator[ast.AST]:
    """Walk a lexical body without accidentally treating nested locals as outer bindings."""
    for node in body:
        yield node
        if isinstance(node, SCOPES):
            # Headers are evaluated in the surrounding scope; skip only the body.
            yield from _nodes([
                sub for field, value in ast.iter_fields(node) if field != "body"
                for sub in (value if isinstance(value, list) else [value])
                if isinstance(sub, ast.AST)
            ], descend_comprehensions=descend_comprehensions)
        elif descend_comprehensions or not isinstance(node, COMPREHENSIONS):
            yield from _nodes(list(ast.iter_child_nodes(node)), descend_comprehensions=descend_comprehensions)


def _imported(node: ast.Import | ast.ImportFrom) -> dict[str, Origin]:
    if isinstance(node, ast.Import):
        return {
            name.asname or name.name.split(".")[0]:
                Origin(module=True, trace=DOMAIN)
                if name.asname and name.name == DOMAIN else UNKNOWN
            for name in node.names
        }
    return {
        name.asname or name.name:
            Origin(name.name, name.name, callable=True)
            if node.level == 0 and node.module == DOMAIN and name.name in HELPERS else
            Origin(module=True, trace=DOMAIN)
            if node.level == 0 and node.module == "menhir.domain" and name.name == "namespace" else UNKNOWN
        for name in node.names
    }


def _binding_names(node: ast.AST) -> tuple[str, ...]:
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return (node.id,)
    if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
        return (node.name,)
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return tuple(_imported(node))
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return tuple(node.names)
    if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
        return (node.name,)
    if isinstance(node, ast.MatchMapping) and node.rest:
        return (node.rest,)
    return ()


def _assignment_expressions(name: str, nodes: list[ast.AST]) -> list[str]:
    expressions = []
    for node in nodes:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr, ast.AugAssign)):
            targets = [node.target]
        else:
            continue
        if node.value is not None and any(isinstance(t, ast.Name) and t.id == name for t in targets):
            expressions.append(ast.unparse(node.value))
    return expressions


def _params(node: ast.arguments) -> tuple[str, ...]:
    return tuple(
        n.arg for n in [*node.posonlyargs, *node.args, *node.kwonlyargs, node.vararg, node.kwarg]
        if n is not None
    )


def _literal_key(node: ast.AST) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


class _Scope:
    def __init__(self, visitor: "_Census", body: list[ast.stmt], label: str,
                 inherited: dict[str, Origin], params: tuple[str, ...] = ()) -> None:
        self.visitor = visitor
        self.body = body
        self.label = label
        # A second binding, branch-only binding, parameter, or unknown import invalidates
        # the proof for that identifier, even if both assignments happen to match.
        nodes = list(_nodes(body))
        counts = Counter(n for node in nodes for n in _binding_names(node))
        counts.update(params)
        # An assignment expression in a comprehension binds in its containing
        # scope, unlike the comprehension loop target.
        counts.update(
            name for comp in nodes if isinstance(comp, COMPREHENSIONS)
            for inner in _nodes(list(ast.iter_child_nodes(comp)), descend_comprehensions=True)
            if isinstance(inner, ast.NamedExpr) for name in _binding_names(inner.target)
        )
        # Stores declared global inside a nested scope may replace a module binding.
        # A nested nonlocal can replace a local too. Do not infer call order.
        externally_bound = visitor.global_names if label == "<module>" else {
            name for stmt in body for node in ast.walk(stmt)
            if isinstance(node, ast.Nonlocal) for name in node.names
        }
        wildcard = any(
            isinstance(n, ast.ImportFrom) and any(a.name == "*" for a in n.names) for n in nodes
        )
        self.provable = set() if wildcard else {
            n for n, count in counts.items() if count == 1 and n not in externally_bound
        }
        self.bound = set(counts)
        self.symbols = inherited | {name: Origin(trace=f"unverified binding {name}") for name in self.bound}
        for name in params:
            self.symbols[name] = Origin(trace=f"parameter {name}")
        for name in self.bound:
            if counts[name] > 1:
                expressions = _assignment_expressions(name, nodes)
                if expressions:
                    self.symbols[name] = Origin(trace=f"multiple definitions: {'; '.join(expressions)}")
        if wildcard:
            self.symbols = dict.fromkeys(self.symbols, UNKNOWN)
        self.contracts = BindingContracts(self, nodes) if visitor.include_contracts else None

    def bind(self, name: str, value: Origin) -> None:
        if name in self.provable:
            self.symbols[name] = value

    def origin(self, value: ast.expr) -> Origin:
        if isinstance(value, ast.Name):
            return self.symbols.get(value.id, UNKNOWN)
        if isinstance(value, ast.Attribute) and value.attr in HELPERS:
            receiver = self.origin(value.value)
            if receiver.module and value.attr not in self.visitor.modified_helpers:
                return Origin(value.attr, value.attr, callable=True)
        if isinstance(value, ast.Call):
            fn = self.origin(value.func)
            if fn.callable and fn.role not in self.visitor.modified_helpers:
                # Keep the actual call, not just the helper name, in legacy identities.
                return Origin(fn.role, ast.unparse(value))
        if isinstance(value, ast.IfExp):
            yes, no = self.origin(value.body), self.origin(value.orelse)
            if yes.role and yes.role == no.role and not (yes.callable or no.callable):
                return Origin(yes.role, f"{yes.trace} if {ast.unparse(value.test)} else {no.trace}")
        return Origin(trace=ast.unparse(value))

    def check(self, node: ast.AST, label: str, value: ast.expr, role: str, *, context: str = "") -> None:
        origin = self.origin(value)
        if origin.role != role or origin.callable or origin.module:
            self.visitor.findings.append(Finding(
                self.visitor.path, self.label, node.lineno, label, ast.unparse(value), origin.trace, role, context,
            ))

    def assign(self, target: ast.expr, value: ast.expr) -> None:
        if isinstance(target, (ast.Tuple, ast.List)):
            values = value.elts if isinstance(value, (ast.Tuple, ast.List)) and len(target.elts) == len(value.elts) else None
            for i, item in enumerate(target.elts):
                self.assign(item, values[i] if values is not None else ast.copy_location(ast.Name(id="<unpacked>", ctx=ast.Load()), value))
            return
        if isinstance(target, ast.Starred):
            self.assign(target.value, ast.copy_location(ast.Name(id="<starred>", ctx=ast.Load()), value))
            return
        if isinstance(target, ast.Name) and target.id in LOCAL_KEYS:
            self.check(target, target.id, value, LOCAL_KEYS[target.id])
        if isinstance(target, ast.Attribute) and target.attr in MAP_KEYS:
            self.check(target, ast.unparse(target), value, MAP_KEYS[target.attr])
        if isinstance(target, ast.Subscript):
            key = _literal_key(target.slice)
            if key in MAP_KEYS:
                self.check(target, ast.unparse(target), value, MAP_KEYS[key])
            if self.contracts is not None and key == "tenant_namespaces":
                self.check(target, ast.unparse(target), value, SCOPE_NAMES)

    def inspect(self, node: ast.AST) -> None:
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if key is not None and (name := _literal_key(key)) in MAP_KEYS:
                    self.check(key, f"map[{name!r}]", value, MAP_KEYS[name], context=self.visitor.map_context(node))
                if self.contracts is not None and _literal_key(key) == "tenant_namespaces":
                    self.check(key, "map['tenant_namespaces']", value, SCOPE_NAMES, context=self.visitor.map_context(node))
        if isinstance(node, ast.DictComp) and (name := _literal_key(node.key)) in MAP_KEYS:
            # Comprehensions have their own scope; do not trust captures through them.
            inner = _Scope(self.visitor, [], self.label, {})
            inner.check(node.key, f"dict comprehension[{name!r}]", node.value, MAP_KEYS[name])
        if isinstance(node, ast.Call):
            self.inspect_mapping_call(node)
            if self.contracts is not None:
                self.contracts.inspect(node)
        if isinstance(node, ast.Assign):
            for target in node.targets:
                self.assign(target, node.value)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            self.assign(node.target, node.value)
        elif isinstance(node, ast.AugAssign):
            value = ast.BinOp(left=node.target, op=node.op, right=node.value)
            self.assign(node.target, ast.copy_location(value, node.value))

    def inspect_mapping_call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "setdefault" and node.args:
            if (key := _literal_key(node.args[0])) in MAP_KEYS:
                value = node.args[1] if len(node.args) > 1 else ast.Constant(None)
                self.check(node, f"setdefault[{key!r}]", value, MAP_KEYS[key])
        keyword_map = (
            isinstance(func, ast.Attribute) and func.attr == "update"
            or isinstance(func, ast.Name) and func.id == "dict"
        )
        if keyword_map:
            for pair in node.keywords:
                if pair.arg in MAP_KEYS:
                    self.check(pair, f"map keyword[{pair.arg!r}]", pair.value, MAP_KEYS[pair.arg])
                if self.contracts is not None and pair.arg == "tenant_namespaces":
                    self.check(pair, "map keyword['tenant_namespaces']", pair.value, SCOPE_NAMES)

    def top_level_bind(self, node: ast.stmt) -> None:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for name, value in _imported(node).items():
                self.bind(name, value)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    self.bind(target.id, self.origin(node.value))
                    if self.contracts is not None:
                        self.contracts.remember(target.id, node.value)

    def scan(self) -> None:
        for statement in self.body:
            for node in _nodes([statement]):
                if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
                    # Trust only names already available at the declaration.
                    self.visitor.nested_scope(self, node)
                else:
                    self.inspect(node)
            self.top_level_bind(statement)


class _Census:
    def __init__(self, path: str, tree: ast.Module, include_contracts: bool) -> None:
        self.path = path
        self.include_contracts = include_contracts
        self.findings: list[Finding] = []
        self.parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
        self.global_names = {name for node in self.parents if isinstance(node, ast.Global) for name in node.names}
        # Syntactic stores through any alias may modify the canonical module.
        # Conservatively withhold proof for that helper throughout the source.
        self.modified_helpers = {
            node.attr for node in self.parents if isinstance(node, ast.Attribute)
            and isinstance(node.ctx, (ast.Store, ast.Del)) and node.attr in HELPERS
        }

    def map_context(self, node: ast.Dict) -> str:
        parent = self.parents[node]
        if isinstance(parent, ast.Assign):
            sink = "assign " + ", ".join(ast.unparse(target) for target in parent.targets)
        elif isinstance(parent, ast.AnnAssign):
            sink = f"assign {ast.unparse(parent.target)}"
        elif isinstance(parent, ast.Call):
            sink = f"call {ast.unparse(parent.func)} arg {parent.args.index(node)}"
        elif isinstance(parent, ast.keyword):
            call = self.parents[parent]
            assert isinstance(call, ast.Call)
            sink = f"call {ast.unparse(call.func)} keyword {parent.arg}"
        else:
            sink = type(parent).__name__
        # Canonicalized literal syntax, not line numbers or runtime query text.
        digest = sha256(ast.unparse(node).encode("utf-8")).hexdigest()
        return f"{sink}; map sha256:{digest}"

    def nested_scope(self, parent: _Scope, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> None:
        inherited = parent.symbols.copy()
        # Python does not close over class attributes in methods. For nested
        # functions, fail closed on names shadowed by the enclosing function.
        if parent.label != "<module>":
            inherited.update(dict.fromkeys(parent.bound, UNKNOWN))
        label = node.name if parent.label == "<module>" else f"{parent.label}.{node.name}"
        nested = _Scope(self, node.body, label, inherited, _params(node.args) if isinstance(node, FUNCTIONS) else ())
        nested.scan()


def findings_for(source: str, path: str, *, include_contracts: bool = False) -> list[Finding]:
    """Return diagnostics for one source file with no runtime imports or execution."""
    tree = ast.parse(source, filename=path)
    census = _Census(path, tree, include_contracts)
    _Scope(census, tree.body, "<module>", {}).scan()
    return census.findings
