"""Print a deterministic JSON inventory of graph access sites (#1158).

Run `python scripts/graph_access_inventory.py` from any directory. This static
review aid includes likely access sites, including helpers and operator scripts.
It does not resolve runtime dispatch. The application boundary tests enforce CI
policy separately. Never emit source text, query bodies, arguments or literals.
"""

from __future__ import annotations

import ast
from importlib.util import resolve_name
import json
from pathlib import Path
import re
from typing import NamedTuple


class Site(NamedTuple):
    path: str
    line: int
    category: str
    symbol: str


_MODULES = (
    "neo4j",
    "redislite",
    "falkordb",
    "graphiti_core",
    "menhir.infrastructure.neo4j",
    "menhir.infrastructure.falkor",
    "menhir.infrastructure.graph_backend",
    "menhir.infrastructure.graphiti",
    "menhir.infrastructure.schema",
)
_CALLS = {
    "construction": {
        "Neo4jRepository",
        "FalkorLiteRepository",
        "FalkorDB",
        "Neo4jDriver",
        "FalkorDriver",
        "driver",
        "open_graph_store",
        "open_graph_snapshot",
        "build_graph_backend",
        "Neo4jBackend",
        "FalkorBackend",
        "select_graph",
    },
    "session": {"session", "verify_connectivity", "_get_driver", "get_driver"},
    "transaction": {
        "begin_transaction",
        "execute_read",
        "execute_write",
        "execute_tx",
        "execute_atomic_writes",
        "read_transaction",
        "write_transaction",
    },
    "graphiti": {
        "Graphiti",
        "GraphitiClient",
        "build_graphiti_driver",
        "graphiti_driver",
        "add_episode",
        "add_episode_bulk",
        "build_indices_and_constraints",
    },
    "schema": {
        "bootstrap_phase_one",
        "phase_one_schema_ready",
        "ensure_vector_indexes",
        "activate_scalar_state",
        "ensure_evidence_lifecycle_schema",
    },
}
_KIND = {name: kind for kind, names in _CALLS.items() for name in names}
_GRAPH = {
    "repo",
    "graph",
    "store",
    "neo4j",
    "driver",
    "tx",
    "session",
    "src",
    "tgt",
    "executor",
}
_CYPHER = re.compile(
    r"^\s*(?://[^\n]*\n\s*)*(?:(?:OPTIONAL\s+)?MATCH|UNWIND|MERGE|CALL|RETURN|"
    r"CREATE\s+(?:\(|INDEX\b|CONSTRAINT\b)|SHOW\s+(?:INDEXES|CONSTRAINTS))",
    re.I,
)


def _name(node: ast.AST) -> str:
    return node.id if isinstance(node, ast.Name) else getattr(node, "attr", "")


def _call_kind(node: ast.Call, name: str) -> str | None:
    receiver = (
        _name(node.func.value).lstrip("_")
        if isinstance(node.func, ast.Attribute)
        else ""
    )
    if name in {"execute_query", "ro_query", "run_cypher", "execute_cypher"}:
        return "query"
    if name in {"execute", "_execute", "run", "query"}:
        arg = (
            node.args[0]
            if node.args
            else next(
                (kw.value for kw in node.keywords if kw.arg in {"query", "cypher"}),
                None,
            )
        )
        if isinstance(arg, ast.JoinedStr) and arg.values:
            arg = arg.values[0]
        if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            return "query" if _CYPHER.match(arg.value) else None
        if (
            name == "_execute"
            or receiver in _GRAPH
            or receiver.endswith(("_repo", "_graph"))
        ):
            return "query"
    if receiver.startswith("graphiti"):
        return "graphiti"
    if name in {"commit", "rollback"} and receiver in {"tx", "transaction"}:
        return "transaction"
    return _KIND.get(name)


def inventory(root: Path) -> list[Site]:
    sites: set[Site] = set()
    for folder in ("src/menhir", "scripts"):
        for path in (root / folder).rglob("*.py"):
            rel = path.relative_to(root).as_posix()
            tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=rel)
            aliases: dict[str, str] = {}
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    prefix = ""
                    if isinstance(node, ast.ImportFrom):
                        prefix = node.module or ""
                        if node.level:
                            package = ".".join(rel.removeprefix("src/").split("/")[:-1])
                            prefix = resolve_name("." * node.level + prefix, package)
                        prefix += "."
                    for alias in node.names:
                        symbol = prefix + alias.name
                        if symbol.split(".")[0] in _MODULES or symbol.startswith(
                            _MODULES[4:]
                        ):
                            sites.add(Site(rel, node.lineno, "import", symbol))
                            if alias.asname:
                                aliases[alias.asname] = alias.name
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    name = _name(node.func)
                    if isinstance(node.func, ast.Name):
                        name = aliases.get(name, name)
                    if kind := _call_kind(node, name):
                        sites.add(Site(rel, node.lineno, kind, name))
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if "migrat" in node.name or "migrat" in path.stem:
                        sites.add(Site(rel, node.lineno, "migration", node.name))
                    if any(
                        isinstance(d, ast.Call) and _name(d.func) == "command"
                        for d in node.decorator_list
                    ):
                        sites.add(Site(rel, node.lineno, "command", node.name))
                elif isinstance(node, ast.Attribute) and node.attr in {
                    "driver",
                    "_driver",
                    "neo4j",
                }:
                    sites.add(Site(rel, node.lineno, "driver", node.attr))
    return sorted(sites)


if __name__ == "__main__":
    print(
        json.dumps(
            [site._asdict() for site in inventory(Path(__file__).resolve().parents[1])],
            indent=2,
        )
    )
