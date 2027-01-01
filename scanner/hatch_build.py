"""Build the scanner from an explicit subset of the same sources used by Menhir.

Keep the two wheels independently uninstallable. Only imports in the staged files
are relocated, leaving the checkout and the server's package initializers alone.
"""

from __future__ import annotations

import ast
import tempfile
from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

MODULES = (
    "config.loopback",
    "domain.belief",
    "domain.remote_host",
    "domain.truth.kinds",
    "domain.utils",
    "infrastructure.git_binding",
    "infrastructure.path_containment",
    "infrastructure.paths",
    "infrastructure.polyglot_treesitter",
    "infrastructure.polyglot_treesitter_bindings",
    "infrastructure.polyglot_treesitter_c_linkage",
    "infrastructure.polyglot_treesitter_call_resolve",
    "infrastructure.polyglot_treesitter_chain",
    "infrastructure.polyglot_treesitter_core",
    "infrastructure.polyglot_treesitter_fields",
    "infrastructure.polyglot_treesitter_file_vars",
    "infrastructure.polyglot_treesitter_imports",
    "infrastructure.polyglot_treesitter_js",
    "infrastructure.polyglot_treesitter_js_calls",
    "infrastructure.polyglot_treesitter_js_syntax",
    "infrastructure.polyglot_treesitter_resolve",
    "infrastructure.polyglot_treesitter_rust",
    "infrastructure.polyglot_treesitter_rust_calls",
    "infrastructure.polyglot_treesitter_rust_types",
    "infrastructure.polyglot_treesitter_rust_uses",
    "infrastructure.polyglot_treesitter_scope",
    "infrastructure.polyglot_treesitter_symbols",
    "infrastructure.polyglot_treesitter_type_text",
    "infrastructure.project_scanner",
    "infrastructure.project_scanner_calls",
    "infrastructure.project_scanner_classification",
    "infrastructure.project_scanner_core",
    "infrastructure.project_scanner_dependencies",
    "infrastructure.project_scanner_edges",
    "infrastructure.project_scanner_imports",
    "infrastructure.project_scanner_lean",
    "infrastructure.project_scanner_lean_symbols",
    "infrastructure.project_scanner_name_uses",
    "infrastructure.project_scanner_selection",
    "infrastructure.project_scanner_symbols",
    "infrastructure.scan_memory",
    "infrastructure.scan_memory_links",
    "infrastructure.scan_memory_python",
    "infrastructure.text_io",
    "snapshot.observation",
    "snapshot.observation_envelope",
    "snapshot.observation_scan",
    "snapshot.policy",
    "snapshot.protocol",
    "snapshot.protocol_digest",
    "snapshot.protocol_records",
    "snapshot.upload_client",
)


def relocate(path: Path) -> str:
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines(keepends=True)
    for node in ast.walk(ast.parse(source, filename=str(path))):
        if isinstance(node, ast.Import) and any(
            name.name.split(".")[0] == "menhir" for name in node.names
        ):
            raise ValueError(f"Use from menhir.module import name in {path.name}")
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if node.module.split(".")[0] != "menhir":
            continue
        if node.module.removeprefix("menhir.") not in MODULES:
            raise ValueError(f"Unlisted scanner import in {path.name}: {node.module}")
        lines[node.lineno - 1] = lines[node.lineno - 1].replace(
            "menhir.", "menhir_scanner.", 1
        )
    return "".join(lines)


class ScannerBuildHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        if version == "editable":
            # The vendored modules exist only as rewritten copies made at wheel build time;
            # an editable install would silently lack menhir_scanner.snapshot and friends.
            raise RuntimeError(
                "The scanner cannot be installed in editable mode: its menhir modules are "
                "vendored at build time. Use 'pip install ./scanner' instead of "
                "'pip install -e scanner'."
            )
        root = Path(self.root)
        # The source distribution carries the unchanged allowlist under shared/.
        shared = root / "shared"
        source = shared if shared.is_dir() else root.parent
        self.stage = tempfile.TemporaryDirectory()
        include = build_data["force_include"]
        for name in ("LICENSE", "NOTICE"):
            include[str(source / name)] = (
                f"shared/{name}"
                if self.target_name == "sdist"
                else f"menhir_scanner/{name}"
            )
        for module in MODULES:
            relative = Path(*module.split(".")).with_suffix(".py")
            path = source / "src" / "menhir" / relative
            if self.target_name == "sdist":
                include[str(path)] = f"shared/src/menhir/{relative.as_posix()}"
                continue
            staged = Path(self.stage.name) / relative
            staged.parent.mkdir(exist_ok=True, parents=True)
            staged.write_text(relocate(path), encoding="utf-8", newline="\n")
            include[str(staged)] = f"menhir_scanner/{relative.as_posix()}"

    def finalize(
        self, version: str, build_data: dict[str, Any], artifact_path: str
    ) -> None:
        self.stage.cleanup()
