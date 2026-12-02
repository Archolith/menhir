"""AST boundary ratchet preventing new direct graph-driver access in application layers (#1158).

Application code under ``src/menhir/{api,cli,core,mcp,services,explorer}`` must route
graph reads and writes through ``MemoryGraphAdapter`` / ``GraphBackend`` rather than
importing Neo4j/FalkorDB drivers directly or reaching through raw store escape hatches.

This test pins the exact baseline inventory of existing application-layer driver/store
references as a monotonic ratchet:
- Any NEW file introducing direct driver imports (including aliased imports), ``.neo4j`` /
  ``getattr(..., "neo4j")`` escape hatches, ``.state.repo`` raw store access, or Graphiti
  ``.driver.session`` access fails immediately.
- Any allowlisted file whose direct access has been removed also fails so the allowlist
  shrinks monotonically as #1158 progresses.
"""

from __future__ import annotations

import ast
from pathlib import Path

_SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "menhir"
_APP_DIRS = ("api", "cli", "core", "mcp", "services", "explorer")
_FORBIDDEN_MODULE_PREFIXES = (
    "neo4j",
    "menhir.infrastructure.neo4j",
    "menhir.infrastructure.falkor",
    "falkordb",
    "redislite",
)

# Baseline inventory of existing application-layer files with direct driver/store access.
# Do NOT add entries here — route new code through GraphBackend / MemoryGraphAdapter.
# Remove entries as each file is decoupled under #1158.
_LEGACY_DIRECT_ACCESS_ALLOWLIST: frozenset[str] = frozenset(
    {
        "api/server_support.py",
        "cli/artifacts.py",
        "cli/beacon.py",
        "cli/bootstrap.py",
        "cli/ingest_apply.py",
        "cli/ingest_plan.py",
        "cli/ingest_replay.py",
        "cli/retire_cmd.py",
        "cli/secrets_cmd.py",
        "cli/serve_ops.py",
        "core/backend_runtime_data_ops.py",
        "core/bootstrap.py",
        "core/runtime.py",
        "core/runtime_preflight.py",
        "explorer/app.py",
        "services/enrichment_steps.py",
        "services/erasure_coordinator.py",
        "services/graphiti_replay.py",
        "services/ingest_worker.py",
        "services/lifecycle_conflicts.py",
        "services/maintenance_scheduler.py",
        "services/project_identity_service.py",
        "services/recall_support.py",
        "services/retire_judge.py",
        "services/saga_preflight.py",
        "services/saga_writer_heartbeat.py",
        "services/saga_writer_outcomes.py",
    }
)


def _is_forbidden_module(module: str) -> bool:
    return any(
        module == prefix or module.startswith(f"{prefix}.")
        for prefix in _FORBIDDEN_MODULE_PREFIXES
    )


def _scan_direct_driver_access(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    reasons: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_forbidden_module(alias.name):
                    reasons.add(f"import:{alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            if _is_forbidden_module(node.module):
                reasons.add(f"from:{node.module}")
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
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "driver"
        ):
            reasons.add("attr:.driver.session")
    return sorted(reasons)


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

    unexpected = sorted(set(found) - _LEGACY_DIRECT_ACCESS_ALLOWLIST)
    assert not unexpected, (
        "New direct graph-driver/store access introduced in application layers "
        "(route through GraphBackend / MemoryGraphAdapter instead):\n"
        + "\n".join(f"  {rel}: {', '.join(found[rel])}" for rel in unexpected)
    )

    cleaned = sorted(_LEGACY_DIRECT_ACCESS_ALLOWLIST - set(found))
    assert not cleaned, (
        "Files were cleaned of direct graph-driver access; remove them from "
        "_LEGACY_DIRECT_ACCESS_ALLOWLIST to tighten the ratchet:\n"
        + "\n".join(f"  {rel}" for rel in cleaned)
    )
