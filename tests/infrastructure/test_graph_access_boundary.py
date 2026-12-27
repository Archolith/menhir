"""AST boundary ratchet preventing new direct graph-driver access in application layers (#1158).

Application code under ``src/menhir/{api,cli,core,mcp,services,explorer}`` must route
graph reads and writes through ``MemoryGraphAdapter`` / ``GraphBackend`` rather than
importing Neo4j/FalkorDB drivers directly or reaching through raw store escape hatches.

The checks reject direct driver imports (including aliases and re-exports), raw driver and
store attributes, and direct Cypher calls. Application files have no exemptions.
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

_SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "menhir"
_APP_DIRS = ("api", "cli", "core", "mcp", "services", "explorer")
_FORBIDDEN_MODULE_PREFIXES = (
    "neo4j",
    "menhir.infrastructure.neo4j",
    "menhir.infrastructure.neo4j_backend",
    "menhir.infrastructure.falkor_backend",
    "menhir.infrastructure.falkor",
    "menhir.infrastructure.falkor_structure_publication",
    "falkordb",
    "graphiti_core.driver",
    "redislite",
)

_BACKEND_NAMES = frozenset({"backend", "_backend", "graph_backend"})
_RAW_QUERY_RECEIVERS = frozenset({"graph", "_graph", "repo", "_repo", "store", "_store", "src", "tgt", "driver", "_driver"})
_CYPHER_START = re.compile(
    r"^\s*(?:(?:MATCH|OPTIONAL MATCH|MERGE|CREATE)\s*\(|UNWIND\b|"
    r"CALL\s*(?:db\.|\{)|RETURN\b|SHOW\s+(?:INDEXES|CONSTRAINTS|DATABASES)\b|"
    r"WITH\b[\s\S]{0,160}\b(?:MATCH|UNWIND)\s*\()",
    re.IGNORECASE,
)


def _is_getattr(node: ast.AST, names: frozenset[str]) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value in names
    )


def _is_backend_ref(node: ast.AST, aliases: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in aliases
    if isinstance(node, ast.Attribute):
        return node.attr in _BACKEND_NAMES
    return _is_getattr(node, _BACKEND_NAMES) or (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "build_graph_backend"
    )


def _backend_aliases(tree: ast.AST) -> set[str]:
    """Names in *tree* that refer to a ``GraphBackend`` (seed names + inference)."""
    aliases = set(_BACKEND_NAMES)
    assignments: list[tuple[ast.AST, ast.AST]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            assignments.extend((target, node.value) for target in node.targets)
        elif isinstance(node, ast.NamedExpr) or (isinstance(node, ast.AnnAssign) and node.value is not None):
            assignments.append((node.target, node.value))
        elif (
            isinstance(node, ast.arg)
            and isinstance(node.annotation, ast.Name)
            and node.annotation.id == "GraphBackend"
        ):
            aliases.add(node.arg)
    while True:
        inferred = {
            target.id
            for target, value in assignments
            if isinstance(target, ast.Name) and _is_backend_ref(value, aliases)
        }
        if inferred <= aliases:
            break
        aliases.update(inferred)
    return aliases


def _backend_store_accesses(path: Path) -> Counter[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    aliases = _backend_aliases(tree)

    accesses: Counter[str] = Counter()
    for node in ast.walk(tree):
        receiver = None
        if isinstance(node, ast.Attribute) and node.attr == "store":
            receiver = node.value
        elif isinstance(node, ast.Call) and _is_getattr(node, frozenset({"store"})):
            receiver = node.args[0]
        if receiver is None or not _is_backend_ref(receiver, aliases):
            continue
        scopes = []
        owner = parents.get(node)
        while owner is not None:
            if isinstance(owner, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                scopes.append(owner.name)
            owner = parents.get(owner)
        accesses[".".join(reversed(scopes)) or "<module>"] += 1
    return accesses


def test_application_does_not_add_raw_backend_store_access() -> None:
    observed = {}
    for directory in _APP_DIRS:
        for path in (_SRC_ROOT / directory).rglob("*.py"):
            if accesses := _backend_store_accesses(path):
                observed[path.relative_to(_SRC_ROOT).as_posix()] = dict(accesses)
    assert not observed, f"Route raw backend.store access through GraphBackend: {observed}"


def _raw_graph_query_lines(path: Path) -> list[int]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    lines = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in {"execute", "execute_read", "execute_write", "execute_tx", "execute_query", "query", "ro_query", "run"}:
            continue
        receiver = node.func.value
        name = receiver.id if isinstance(receiver, ast.Name) else getattr(receiver, "attr", None)
        query = node.args[0] if node.args else next(
            (kw.value for kw in node.keywords if kw.arg == "query"), None
        )
        if isinstance(query, ast.JoinedStr) and query.values:
            query = query.values[0]
        cypher = isinstance(query, ast.Constant) and isinstance(query.value, str) and _CYPHER_START.match(query.value)
        if name in _RAW_QUERY_RECEIVERS or cypher:
            lines.add(node.lineno)
    return sorted(lines)


def test_application_does_not_execute_raw_graph_queries() -> None:
    observed = {}
    for directory in _APP_DIRS:
        for path in (_SRC_ROOT / directory).rglob("*.py"):
            if lines := _raw_graph_query_lines(path):
                observed[path.relative_to(_SRC_ROOT).as_posix()] = lines
    assert not observed, f"Route raw graph queries through GraphBackend: {observed}"


def test_raw_graph_query_check_accepts_sqlite_and_rejects_cypher(tmp_path: Path) -> None:
    probe = tmp_path / "application.py"
    probe.write_text(
        'conn.execute("SELECT 1")\n'
        'repo.execute(GraphQuery)\n'
        'connection.execute(f"MATCH (n {{uuid: {node_id}}}) RETURN n")\n',
        encoding="utf-8",
    )
    assert _raw_graph_query_lines(probe) == [2, 3]


def test_graph_store_escape_is_found_after_alias_and_reflection(tmp_path: Path) -> None:
    probe = tmp_path / "application.py"
    probe.write_text(
        'def direct(adapter):\n'
        '    return adapter.backend.store.execute("RETURN 1")\n'
        'def indirect(adapter):\n'
        '    first = getattr(adapter, "backend")\n'
        '    another = first\n'
        '    raw = getattr(another, "store")\n'
        '    return raw.execute("RETURN 1")\n'
        'def unrelated(run):\n'
        '    return run.store.drop_episode(run.run_id)\n',
        encoding="utf-8",
    )
    assert _backend_store_accesses(probe) == {"direct": 1, "indirect": 1}


def _is_forbidden_module(module: str) -> bool:
    return any(
        module == prefix or module.startswith(f"{prefix}.")
        for prefix in _FORBIDDEN_MODULE_PREFIXES
    )


def _scan_direct_driver_access(path: Path, *, package: str | None = None) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    if package is None and path.is_relative_to(_SRC_ROOT):
        package = ".".join(("menhir", *path.relative_to(_SRC_ROOT).parts[:-1]))
    reasons: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_module(alias.name):
                    reasons.add(f"import:{alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level and package:
                module = resolve_name("." * node.level + module, package)
            if _is_forbidden_module(module):
                reasons.add(f"from:{module}")
            elif module == "menhir.infrastructure":
                for alias in node.names:
                    if alias.name in {"Neo4jRepository", "FalkorLiteRepository"} or _is_forbidden_module(
                        f"{module}.{alias.name}"
                    ):
                        reasons.add(f"from:{module}.{alias.name}")
        elif (
            _is_getattr(node, frozenset({"repo"}))
            and isinstance(node.args[0], ast.Attribute)
            and node.args[0].attr == "state"
        ):
            reasons.add("getattr:.state.repo")
        elif isinstance(node, ast.Attribute) and node.attr == "neo4j":
            reasons.add("attr:.neo4j")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "neo4j"
        ):
            reasons.add("getattr:neo4j")
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "repo"
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "state"
        ):
            reasons.add("attr:.state.repo")
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "driver"
            and isinstance(node.value, ast.Attribute)
            and "graphiti" in node.value.attr.lower()
        ):
            reasons.add("attr:graphiti.driver")
        elif (
            isinstance(node, ast.Attribute)
            and node.attr == "session"
            and isinstance(node.value, (ast.Attribute, ast.Name))
            and getattr(node.value, "attr", getattr(node.value, "id", None)) in {"driver", "_driver"}
        ):
            reasons.add("attr:.driver.session")
    return sorted(reasons)


def test_driver_guard_rejects_reexported_repository_imports(tmp_path: Path) -> None:
    probe = tmp_path / "application.py"
    probe.write_text(
        "from menhir.infrastructure import Neo4jRepository as Driver\n",
        encoding="utf-8",
    )
    assert _scan_direct_driver_access(probe) == ["from:menhir.infrastructure.Neo4jRepository"]


def _reads_neo4j_password(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute) and node.attr == "neo4j_password":
        return True
    if _is_getattr(node, frozenset({"neo4j_password"})):
        return True
    if isinstance(node, ast.Subscript):
        return (
            isinstance(node.slice, ast.Constant)
            and node.slice.value == "NEO4J_PASSWORD"
            and ast.unparse(node.value) in {"os.environ", "environ"}
        )
    return (
        isinstance(node, ast.Call)
        and bool(node.args)
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "NEO4J_PASSWORD"
        and ast.unparse(node.func) in {"os.getenv", "getenv", "os.environ.get", "environ.get"}
    )


def test_neo4j_password_is_resolved_at_the_backend_boundary() -> None:
    bypasses = []
    for path in _SRC_ROOT.rglob("*.py"):
        relative = path.relative_to(_SRC_ROOT).as_posix()
        if relative == "infrastructure/graph_backend.py" or relative.startswith("config/"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if _reads_neo4j_password(node):
                bypasses.append(f"{relative}:{node.lineno}")
    assert not bypasses, f"Resolve Neo4j credentials through GraphBackend: {bypasses}"


def test_credential_guard_detects_direct_settings_and_environment_reads() -> None:
    for source in ('settings.neo4j_password', 'os.getenv("NEO4J_PASSWORD")', 'environ["NEO4J_PASSWORD"]'):
        assert _reads_neo4j_password(ast.parse(source, mode="eval").body)


def test_no_new_direct_graph_driver_access_in_application_layers() -> None:
    found: dict[str, list[str]] = {}
    for subdir in _APP_DIRS:
        base = _SRC_ROOT / subdir
        if not base.is_dir():
            continue
        for py in sorted(base.rglob("*.py")):
            reasons = _scan_direct_driver_access(py)
            if reasons:
                found[py.relative_to(_SRC_ROOT).as_posix()] = reasons

    assert not found, (
        "Direct graph-driver/store access in application layers "
        "(route through GraphBackend / MemoryGraphAdapter instead):\n"
        + "\n".join(f"  {rel}: {', '.join(found[rel])}" for rel in sorted(found))
    )


def test_memory_graph_adapter_has_no_direct_store_queries_or_backend_dispatch() -> None:
    """MemoryGraphAdapter must delegate all graph access and backend dispatch to GraphBackend."""
    violations: list[str] = []
    for adapter_path in sorted(_SRC_ROOT.glob("infrastructure/memory_graph_adapter*.py")):
        tree = ast.parse(adapter_path.read_text(encoding="utf-8"), filename=str(adapter_path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name == "__post_init__":
                    continue
                for sub in ast.walk(node):
                    if (
                        isinstance(sub, ast.Attribute)
                        and isinstance(sub.value, ast.Name)
                        and sub.value.id == "self"
                        and sub.attr == "neo4j"
                    ):
                        violations.append(
                            f"{adapter_path.name}:{node.name}:{sub.lineno} references self.neo4j"
                        )
                    if (
                        isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Attribute)
                        and sub.func.attr in {"execute", "execute_write", "execute_tx"}
                    ):
                        violations.append(
                            f"{adapter_path.name}:{node.name}:{sub.lineno} calls .{sub.func.attr}()"
                        )
                    if isinstance(sub, ast.ImportFrom) and sub.module == "menhir.infrastructure.falkor":
                        violations.append(
                            f"{adapter_path.name}:{node.name}:{sub.lineno} imports falkor at runtime"
                        )
    assert not violations, (
        "MemoryGraphAdapter must not execute queries or branch on backend types directly:\n"
        + "\n".join(f"  {v}" for v in sorted(set(violations)))
    )


def _graph_backend_operations() -> set[str]:
    """Operation names derived from the ``GraphBackend`` class definition itself."""
    path = _SRC_ROOT / "infrastructure" / "graph_backend.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "GraphBackend":
            return {
                item.name
                for item in node.body
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                and not item.name.startswith("_")
            }
    raise AssertionError("GraphBackend class not found in graph_backend.py")


def _annotation_names_graph_backend(annotation: ast.AST | None) -> bool:
    return any(
        isinstance(node, ast.Name) and node.id == "GraphBackend"
        for node in ast.walk(annotation or ast.AST())
    )


def _is_proven_backend_ref(
    node: ast.AST, proven_names: set[str], proven_attrs: set[str]
) -> bool:
    """True only for receivers provably typed ``GraphBackend`` in this file.

    Application code mostly talks to the core backend facade (``backend.close_todo``
    and friends), which is *not* a ``GraphBackend``; counting those receivers would
    inventory the facade, not the graph boundary. Provenance is therefore narrow:
    ``GraphBackend``-annotated parameters/attributes, values assigned from
    ``build_graph_backend(...)``, and aliases of proven names.
    """
    if isinstance(node, ast.Name):
        return node.id in proven_names
    if isinstance(node, ast.Attribute):
        return node.attr in proven_attrs
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "build_graph_backend"
    )


def _scope_nodes(root: ast.AST) -> Iterator[ast.AST]:
    """Nodes owned by *root* scope: stops at nested function/class boundaries."""
    stack = list(ast.iter_child_nodes(root))
    while stack:
        node = stack.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        yield node
        stack.extend(ast.iter_child_nodes(node))


def _backend_operation_invocations(path: Path) -> set[str]:
    """``GraphBackend`` operation names invoked on a proven backend receiver in *path*.

    Provenance is scope-aware: a name is a backend only inside the function that
    annotated or assigned it one (a same-named parameter of another type in a
    different function must not lend it provenance).
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    # Class-level ``_backend: GraphBackend`` attributes are proven wherever ``self``
    # (or any holder) is read through that attribute name.
    class_attrs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if (
                    isinstance(item, ast.AnnAssign)
                    and _annotation_names_graph_backend(item.annotation)
                    and isinstance(item.target, ast.Name)
                ):
                    class_attrs.add(item.target.id)

    operations: set[str] = set()
    scopes: list[ast.AST] = [tree]
    scopes.extend(
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    )
    for scope in scopes:
        proven_names: set[str] = set()
        proven_attrs: set[str] = set(class_attrs)
        assignments: list[tuple[ast.AST, ast.AST]] = []
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            all_args = (*scope.args.posonlyargs, *scope.args.args, *scope.args.kwonlyargs)
            if scope.args.vararg and _annotation_names_graph_backend(scope.args.vararg.annotation):
                proven_names.add(scope.args.vararg.arg)
            if scope.args.kwarg and _annotation_names_graph_backend(scope.args.kwarg.annotation):
                proven_names.add(scope.args.kwarg.arg)
            for arg in all_args:
                if _annotation_names_graph_backend(arg.annotation):
                    proven_names.add(arg.arg)
        for node in _scope_nodes(scope):
            if isinstance(node, ast.AnnAssign):
                if _annotation_names_graph_backend(node.annotation):
                    if isinstance(node.target, ast.Name):
                        proven_names.add(node.target.id)
                    elif isinstance(node.target, ast.Attribute):
                        proven_attrs.add(node.target.attr)
                if node.value is not None:
                    assignments.append((node.target, node.value))
            elif isinstance(node, ast.Assign):
                assignments.extend((target, node.value) for target in node.targets)
            elif isinstance(node, ast.NamedExpr):
                assignments.append((node.target, node.value))
        while True:
            grew = False
            for target, value in assignments:
                if not _is_proven_backend_ref(value, proven_names, proven_attrs):
                    continue
                if isinstance(target, ast.Name) and target.id not in proven_names:
                    proven_names.add(target.id)
                    grew = True
                elif isinstance(target, ast.Attribute) and target.attr not in proven_attrs:
                    proven_attrs.add(target.attr)
                    grew = True
            if not grew:
                break
        for node in _scope_nodes(scope):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and _is_proven_backend_ref(node.func.value, proven_names, proven_attrs)
            ):
                operations.add(node.func.attr)
    return operations


def test_backend_operations_invoked_from_app_layers_are_declared_on_graph_backend() -> None:
    """Source-derived inventory (#1257): every operation application code invokes on a
    ``GraphBackend`` must be declared on the base class, so both engines either
    implement it or raise the named missing-operation error. The failure message
    carries the full derived inventory (operation -> invoking files)."""
    declared = _graph_backend_operations()
    inventory: dict[str, list[str]] = {}
    for directory in _APP_DIRS:
        for path in (_SRC_ROOT / directory).rglob("*.py"):
            for operation in _backend_operation_invocations(path):
                inventory.setdefault(operation, []).append(
                    path.relative_to(_SRC_ROOT).as_posix()
                )
    unknown = {op: sorted(files) for op, files in inventory.items() if op not in declared}
    assert not unknown, (
        "Application code invokes operations not declared on GraphBackend "
        f"(declare them there so both engines implement or refuse by name): {unknown}\n"
        "Derived GraphBackend operation inventory (operation -> invoking files):\n"
        + "\n".join(
            f"  {op}: {', '.join(sorted(inventory.get(op, [])))}"
            for op in sorted(declared)
        )
    )


def test_backend_operation_inventory_detects_declared_and_unknown_ops(tmp_path: Path) -> None:
    probe = tmp_path / "application.py"
    probe.write_text(
        "def handler(backend: GraphBackend):\n"
        "    backend.todos()\n"
        "    alias = backend\n"
        "    alias.some_new_operation()\n"
        "    other.fetch_memory_by_uuid('u1')\n"
        "    facade.close_todo('t1')\n"
        "    build_graph_backend(store).candidates()\n"
        "class Holder:\n"
        "    _backend: GraphBackend | None = None\n"
        "    def run(self):\n"
        "        return self._backend.verifiers()\n",
        encoding="utf-8",
    )
    assert _backend_operation_invocations(probe) == {
        "todos",
        "some_new_operation",
        "candidates",
        "verifiers",
    }
    assert {"todos", "fetch_memory_by_uuid"} <= _graph_backend_operations()
    assert "some_new_operation" not in _graph_backend_operations()
