"""TypeScript and JavaScript imports that need the project's configuration to follow (#1487)."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from menhir.infrastructure.polyglot_treesitter import is_treesitter_available
from menhir.infrastructure.project_scanner import ProjectScanner, ProjectScanResult

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not is_treesitter_available(), reason="tree-sitter-language-pack not installed"),
]


def _scan(root: Path, files: dict[str, str | dict]) -> ProjectScanResult:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if isinstance(text, str) else json.dumps(text), encoding="utf-8")
    return ProjectScanner().scan(root, name="demo")


def _imports(scan: ProjectScanResult, source: str) -> set[str]:
    return {e.target_path for e in scan.imports if e.source_path == source}


def _calls(scan: ProjectScanResult) -> set[tuple[str, str]]:
    return {(c.caller_path, c.callee_path) for c in scan.call_edges}


LOAD = "export function load() { return 1; }\n"
USE = "export function use() { return load(); }\n"


# --- tsconfig ---------------------------------------------------------------------------------------


def test_a_path_alias_links_the_import_and_the_call(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        # Comments and trailing commas are normal in this file, and "//" can stand in a string.
        "tsconfig.json": '{ // aliases\n "compilerOptions": { "outDir": "http://x", "paths": { "@/*": ["./src/*"], }, }, }',
        "src/data/api.ts": LOAD,
        "src/page.tsx": 'import { load } from "@/data/api";\n' + USE,
    })
    assert _imports(scan, "src/page.tsx") == {"src/data/api.ts"}
    assert ("src/page.tsx::use", "src/data/api.ts::load") in _calls(scan)
    assert scan.files_unfollowed_imports == 0


@pytest.mark.parametrize(
    "configs",
    [
        {"tsconfig.json": {"compilerOptions": {"baseUrl": "./src", "paths": {"~lib/*": ["lib/*"]}}}},
        {"jsconfig.json": {"compilerOptions": {"paths": {"~lib/*": ["missing/*", "src/lib/*"]}}}},
        {
            "tsconfig.json": {"extends": ["./config/other", "./config/base.json"]},
            "config/other.json": {"compilerOptions": {"paths": {"x": ["y"]}}},
            "config/base.json": {"compilerOptions": {"paths": {"~lib/*": ["../src/lib/*"]}}},
        },
        {
            "tsconfig.json": {"files": [], "references": [{"path": "./tsconfig.app.json"}]},
            "tsconfig.app.json": {"compilerOptions": {"paths": {"~lib/*": ["${configDir}/src/lib/*"]}}},
        },
    ],
    ids=["base url", "second target", "extends", "references"],
)
def test_where_an_alias_can_be_configured(tmp_path: Path, configs: dict[str, str | dict]) -> None:
    scan = _scan(tmp_path, {**configs, "src/lib/a.ts": LOAD, "src/b.ts": 'import { load } from "~lib/a";\n' + USE})
    assert _imports(scan, "src/b.ts") == {"src/lib/a.ts"}


def test_the_nearest_config_and_the_longest_pattern_decide(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "tsconfig.json": {"compilerOptions": {"paths": {"@/*": ["./src/*"], "@/ui/*": ["./ui/*"]}}},
        "app/tsconfig.json": {"compilerOptions": {"paths": {"@/*": ["./own/*"]}}},
        "src/ui/button.ts": LOAD, "ui/button.ts": LOAD, "app/own/ui/button.ts": LOAD,
        "src/a.ts": 'import "@/ui/button";', "app/b.ts": 'import "@/ui/button";',
    })
    assert _imports(scan, "src/a.ts") == {"ui/button.ts"}
    assert _imports(scan, "app/b.ts") == {"app/own/ui/button.ts"}


def test_an_alias_does_not_reach_outside_the_project(tmp_path: Path) -> None:
    scan = _scan(tmp_path / "repo", {
        "tsconfig.json": {"compilerOptions": {"paths": {"@other/*": ["../other/*"], "/x/*": ["/etc/*"]}}},
        "other/a.ts": LOAD, "b.ts": 'import "@other/a"; import "/x/a";',
    })
    assert _imports(scan, "b.ts") == set()
    assert scan.files_unfollowed_imports == 0


def test_an_empty_config_does_not_inherit_the_one_above(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "tsconfig.json": {"compilerOptions": {"paths": {"@/*": ["./src/*"]}}},
        "src/a.ts": LOAD, "app/tsconfig.json": "{}", "app/b.ts": 'import "@/a";',
    })
    assert _imports(scan, "app/b.ts") == set()
    assert scan.files_unfollowed_imports == 1


def test_a_config_loop_ends(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {"tsconfig.json": {"extends": "./tsconfig.json"}, "a.ts": 'import "react";'})
    assert scan.imports == []


# --- packages in the repository -----------------------------------------------------------------------


def _monorepo(manifest: dict, *, version: str = "workspace:*", workspace: str = "pnpm") -> dict[str, str | dict]:
    return {
        **({"pnpm-workspace.yaml": "packages:\n  - 'packages/*'  # members\nsaveExact: true\n"} if workspace == "pnpm"
           else {"package.json": {"name": "root", "workspaces": ["packages/*"]}}),
        "packages/core/package.json": {"name": "@demo/core", **manifest},
        "packages/core/src/index.ts": 'export * from "./load";\n',
        "packages/core/src/load.ts": LOAD,
        "packages/app/package.json": {"name": "app", "dependencies": {"@demo/core": version}},
        "packages/app/main.ts": 'import { load } from "@demo/core";\n' + USE,
    }


@pytest.mark.parametrize(
    "manifest",
    [
        {"exports": {".": {"types": "./dist/types/index.d.ts", "default": "./dist/index.js"}}},
        {"exports": {"demo-source": "./src/index.ts", "default": "./out/bundle.js"}},
        {"exports": "./src/index.js"},
        {"main": "dist/index.js"},
        {"types": "./src/index.ts", "main": "./bundle.js"},
        {},
    ],
    ids=["built exports", "own condition", "one export", "main", "types", "nothing"],
)
def test_a_workspace_package_leads_to_its_source(tmp_path: Path, manifest: dict) -> None:
    scan = _scan(tmp_path, _monorepo(manifest))
    assert _imports(scan, "packages/app/main.ts") == {"packages/core/src/index.ts"}
    assert ("packages/app/main.ts::use", "packages/core/src/load.ts::load") in _calls(scan)


def test_a_package_subpath_follows_exports(tmp_path: Path) -> None:
    files = _monorepo({"exports": {"./*": {"source": "./src/*.js"}, "./private/*": None}})
    files["packages/app/main.ts"] = 'import { load } from "@demo/core/load";\n' + USE
    files["packages/app/other.ts"] = 'import "@demo/core/private/load";\n'
    scan = _scan(tmp_path, files)
    assert _imports(scan, "packages/app/main.ts") == {"packages/core/src/load.ts"}
    assert _imports(scan, "packages/app/other.ts") == set()


def test_a_source_folder_named_like_a_build_folder(tmp_path: Path) -> None:
    files = _monorepo({"exports": {"./types": "./dist/types/index.js"}})
    files["packages/core/src/types/index.ts"] = LOAD
    files["packages/app/main.ts"] = 'import "@demo/core/types";'
    assert _imports(_scan(tmp_path, files), "packages/app/main.ts") == {"packages/core/src/types/index.ts"}


def test_a_published_version_is_not_the_repository_copy(tmp_path: Path) -> None:
    """pnpm links a member only for `workspace:`; npm and Yarn also link one for a plain version."""
    pnpm = _scan(tmp_path / "pnpm", _monorepo({"version": "2.0.0"}, version="^1.0.0"))
    assert _imports(pnpm, "packages/app/main.ts") == set()
    assert pnpm.files_unfollowed_imports == 0
    files = _monorepo({"version": "1.0.1"}, version="^1.0.0")
    fits = _scan(tmp_path / "fits", files)  # whether pnpm links it is set in a file that is not read
    assert _imports(fits, "packages/app/main.ts") == set()
    assert fits.files_unfollowed_imports == 1
    files["pnpm-workspace.yaml"] = f"{files['pnpm-workspace.yaml']}linkWorkspacePackages: true\n"
    assert _imports(_scan(tmp_path / "told", files), "packages/app/main.ts") == {"packages/core/src/index.ts"}
    npm = _scan(tmp_path / "npm", _monorepo({}, version="^1.0.0", workspace="npm"))
    assert _imports(npm, "packages/app/main.ts") == {"packages/core/src/index.ts"}


@pytest.mark.parametrize(
    ("version", "linked", "unfollowed"),
    [
        ("^2.0.0", 1, 0), ("~2.1", 1, 0), (">= 2.0.0 <3", 1, 0), ("1.x || 2.x", 1, 0), ("2.1.3", 1, 0), ("*", 1, 0),
        ("^1.0.0", 0, 0), ("<2.1.3", 0, 0), ("npm:@fork/core@2.1.3", 0, 0), ("someone/core", 0, 0),
        ("git+ssh://git@example.org/core.git", 0, 0),
        ("latest", 0, 1),  # nothing in the repository says which version that is
        ("file:../core", 1, 0),
    ],
)
def test_npm_links_a_member_only_for_a_version_that_fits(
    tmp_path: Path, version: str, linked: int, unfollowed: int
) -> None:
    scan = _scan(tmp_path, _monorepo({"version": "2.1.3"}, version=version, workspace="npm"))
    assert len(_imports(scan, "packages/app/main.ts")) == linked
    assert scan.files_unfollowed_imports == unfollowed


def test_a_workspace_alias_and_an_inline_member_list(tmp_path: Path) -> None:
    files = _monorepo({}) | {"pnpm-workspace.yaml": 'packages: ["packages/*", \'tools\']\n'}
    assert _imports(_scan(tmp_path / "a", files), "packages/app/main.ts") == {"packages/core/src/index.ts"}
    files["packages/app/package.json"] = {"name": "app", "dependencies": {"core": "workspace:@demo/core@*"}}
    files["packages/app/main.ts"] = 'import { load } from "core";\n' + USE
    files["packages/app/sub.ts"] = 'import "core/src/load";'
    scan = _scan(tmp_path / "b", files)
    assert _imports(scan, "packages/app/main.ts") == {"packages/core/src/index.ts"}
    assert _imports(scan, "packages/app/sub.ts") == {"packages/core/src/load.ts"}


def test_a_workspace_dependency_that_is_not_found_is_counted(tmp_path: Path) -> None:
    files = _monorepo({}) | {"pnpm-workspace.yaml": "packages:\n  - packages/app\n"}
    scan = _scan(tmp_path, files)
    assert _imports(scan, "packages/app/main.ts") == set()
    assert scan.files_unfollowed_imports == 1


def test_members_listed_with_braces(tmp_path: Path) -> None:
    files = _monorepo({}, workspace="npm") | {"package.json": {"name": "root", "workspaces": ["packages/{core,app}"]}}
    assert _imports(_scan(tmp_path, files), "packages/app/main.ts") == {"packages/core/src/index.ts"}


def test_an_alias_to_build_output_leads_to_its_source(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "tsconfig.json": {"compilerOptions": {"paths": {"@core/*": ["./core/dist/*"]}}},
        "core/src/load.ts": LOAD, "a.ts": 'import "@core/load";', "b.ts": 'import "@core/generated";',
    })
    assert _imports(scan, "a.ts") == {"core/src/load.ts"}
    assert scan.files_unfollowed_imports == 1  # b.ts: something under core/ was built into that file


def test_a_folder_outside_the_workspace_gets_the_published_package(tmp_path: Path) -> None:
    files = _monorepo({})
    files["docs/package.json"] = {"name": "docs"}
    files["docs/a.ts"] = 'import "@demo/core";'
    assert _imports(_scan(tmp_path, files), "docs/a.ts") == set()


def test_package_imports_and_self_reference(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "package.json": {"name": "me", "exports": {"./load": "./dist/load.js"}, "imports": {"#lib/*": "./src/*.js"}},
        "src/load.ts": LOAD,
        "a.ts": 'import "me/load";', "b.ts": 'import "#lib/load";',
    })
    assert _imports(scan, "a.ts") == _imports(scan, "b.ts") == {"src/load.ts"}


# --- names --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("importing", "barrel"),
    [
        ('import { load } from "./barrel";', 'export { load } from "./load";'),
        ('import { load } from "./barrel";', 'import { load } from "./load";\nexport { load };'),
        ('import { fetchIt as load } from "./barrel";', 'export { load as fetchIt } from "./load";'),
        ('import load from "./barrel";', 'export { load as default } from "./load";'),
        ('import load from "./barrel";', 'import { load as x } from "./load";\nexport default x;'),
        ('import { load } from "./barrel";', 'export * from "./loop";\nexport * from "./load";'),
        ('const { load } = require("./barrel");', 'export { load } from "./load";'),
    ],
)
def test_a_name_is_followed_through_re_exports(tmp_path: Path, importing: str, barrel: str) -> None:
    scan = _scan(tmp_path, {
        "load.ts": LOAD, "barrel.ts": barrel, "loop.ts": 'export * from "./barrel";', "main.ts": f"{importing}\n{USE}",
    })
    assert ("main.ts::use", "load.ts::load") in _calls(scan)


def test_modules_that_re_export_each_other_give_the_same_answer_in_any_order(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "load.ts": LOAD, "loop.ts": 'export * from "./barrel";',
        "barrel.ts": 'export * from "./loop";\nexport * from "./load";',
        "a.ts": 'import { load } from "./loop";\n' + USE, "b.ts": 'import { load } from "./barrel";\n' + USE,
        "c.ts": 'import { load } from "./loop";\n' + USE,
    })
    assert _calls(scan) == {(f"{f}.ts::use", "load.ts::load") for f in "abc"}


@pytest.mark.parametrize(
    ("module", "main"),
    [
        ("function load() {}\nmodule.exports = load;", "const load = require('./m');\n" + USE),
        ("function load() {}\nexports = module.exports = load;", "import load from './m';\n" + USE),
        ("function load() {}\nmodule.exports = { load };", "const { load } = require('./m');\n" + USE),
        ("function load() {}\nmodule.exports = { load };", "const load = require('./m').load;\n" + USE),
        ("function load() {}\nmodule.exports = { load };",
         "export function use() { const { load } = require('./m'); return load(); }"),
        ("export function load() {}",
         "export async function use() { const { load } = await import('./m'); return load(); }"),
    ],
    ids=["whole module", "default import", "object", "property", "inside a function", "awaited import"],
)
def test_common_js_and_nested_imports(tmp_path: Path, module: str, main: str) -> None:
    scan = _scan(tmp_path, {"m.js": module, "main.js": main})
    assert _calls(scan) == {("main.js::use", "m.js::load")}


def test_a_nested_import_counts_only_in_its_block(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "impl.ts": LOAD,
        "wrap.ts": "export async function load() { const { load } = await import('./impl'); return load(); }\n"
                   "export function other(load: any) { return load(); }\n",
        "main.ts": 'import { load } from "./wrap";\n' + USE,
    })
    assert _calls(scan) - {("wrap.ts::other", "wrap.ts::load")} == {
        ("wrap.ts::load", "impl.ts::load"), ("main.ts::use", "wrap.ts::load"),
    }


def test_a_common_js_object_can_rename_a_function(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "api.js": "function a() {}\nfunction run() {}\nfunction stop() {}\n"
                  "module.exports = { run: a, stop: wrap(stop) };\n",
        "main.js": "const { run, stop } = require('./api');\n"
                   "export function use() { run(); }\nexport function end() { stop(); }\n",
    })
    assert _calls(scan) == {("main.js::use", "api.js::a")}


@pytest.mark.parametrize(
    "exported", ["export default { run };", "export default wrap({ run });", "module.exports = { run };"]
)
def test_a_default_export_that_is_an_object(tmp_path: Path, exported: str) -> None:
    scan = _scan(tmp_path, {
        "api.js": f"function run() {{}}\n{exported}\n",
        "main.js": "import api from './api';\nexport function use() { return api.run(); }\n",
    })
    assert _calls(scan) == {("main.js::use", "api.js::run")}


def test_a_class_that_is_the_whole_module(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "foo.js": "class Foo {\n  static bar() { return 1; }\n}\nmodule.exports = Foo;\n",
        "main.js": "const Foo = require('./foo');\nexport function use() { return Foo.bar(); }\n",
    })
    assert _calls(scan) == {("main.js::use", "foo.js::Foo.bar")}


def test_a_type_named_through_a_namespace(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "scene.ts": "export class Scene {\n  draw() { return 1; }\n}\n",
        "main.ts": "import * as api from './scene';\nexport function use(s: api.Scene) { return s.draw(); }\n",
    })
    assert _calls(scan) == {("main.ts::use", "scene.ts::Scene.draw")}


def test_calls_through_a_namespace(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "load.ts": LOAD, "barrel.ts": 'export * as inner from "./load";\nexport * from "./load";',
        "main.ts": 'import * as api from "./barrel";\nimport { inner } from "./barrel";\n'
                   "export function a() { return api.load(); }\nexport function b() { return inner.load(); }\n",
    })
    assert {("main.ts::a", "load.ts::load"), ("main.ts::b", "load.ts::load")} <= _calls(scan)


def test_a_renamed_class_is_followed_for_a_typed_receiver(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "scene.ts": "export class Scene {\n  static of() { return 1; }\n  draw() { return 1; }\n}\n",
        "barrel.ts": 'export { Scene as Stage } from "./scene";',
        "main.ts": 'import { Stage as S } from "./barrel";\n'
                   "export function a(s: S) { return s.draw(); }\nexport function b() { return S.of(); }\n",
    })
    assert {("main.ts::a", "scene.ts::Scene.draw"), ("main.ts::b", "scene.ts::Scene.of")} <= _calls(scan)


def test_a_name_two_modules_export_has_no_target(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "a.ts": LOAD, "b.ts": LOAD, "barrel.ts": 'export * from "./a";\nexport * from "./b";',
        "main.ts": 'import { load } from "./barrel";\n' + USE,
    })
    assert _calls(scan) == set()


def test_a_name_that_was_not_imported_is_not_looked_up_in_imported_files(tmp_path: Path) -> None:
    """`load` is a local value here. The old rule linked it to the only imported file that defines one."""
    scan = _scan(tmp_path, {
        "load.ts": LOAD + "export function make() { return { load }; }\n",
        "main.ts": 'import { make } from "./load";\nexport function use() { const { load } = make(); load(); }\n',
    })
    assert _calls(scan) == {("main.ts::use", "load.ts::make")}


def test_a_member_that_shares_an_imported_name_is_not_the_import(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "store.ts": "export class store {\n  static save() { return 1; }\n}\n",
        "main.ts": 'import * as store from "./other";\nexport function use(x: any) { return x.store.save(); }\n',
        "other.ts": "export function save() { return 1; }\n",
    })
    assert _calls(scan) == set()


def test_dynamic_imports_are_linked(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {"load.ts": LOAD, "main.ts": 'export async function use() { await import("./load"); }\n',
                            "b.ts": "import(`./load`);"})
    assert _imports(scan, "main.ts") == _imports(scan, "b.ts") == {"load.ts"}


# --- what could not be followed -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "unfollowed"),
    [
        ('import "@/data/api";', 1),  # no such npm name, and no config says where it is
        ('import "#internal";', 1),
        ('import "react"; import "@scope/pkg/deep"; import "node:fs";', 0),
        ("const x = import(`./${name}`);", 1),
        ("const x = import(`./${name}.json`);", 0),
        ('import "./generated"; import "./style.css";', 0),  # the path is known, so no indexed file is hidden
    ],
)
def test_unfollowed_imports_are_counted(tmp_path: Path, source: str, unfollowed: int) -> None:
    scan = _scan(tmp_path, {"src/data/api.ts": LOAD, "src/a.ts": source})
    assert scan.files_unfollowed_imports == unfollowed


def test_a_workspace_package_with_no_known_entry_is_counted(tmp_path: Path) -> None:
    assert _scan(tmp_path, _monorepo({"exports": {".": "./lib/bundle.js"}})).files_unfollowed_imports == 1


def test_pages_whose_imports_are_not_read_are_counted(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "a.astro": "---\nimport './b';\n---\n", "b.ts": LOAD,
        "c.vue": "<script>\nimport { ref } from 'vue';\n</script>",  # uses nothing of the project
        "d.svelte": "<script>\nimport { load } from '$lib/load';\n</script>",
    })
    assert scan.files_unfollowed_imports == 2


def test_an_ignored_config_is_not_read(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        ".gitignore": "tsconfig.json\n",
        "tsconfig.json": {"compilerOptions": {"paths": {"@/*": ["./src/*"]}}},
        "src/a.ts": LOAD, "b.ts": 'import "@/a";',
    })
    assert _imports(scan, "b.ts") == set()
    assert scan.files_unfollowed_imports == 1


def test_repeated_open_exports_brackets_are_read_in_linear_time(tmp_path: Path) -> None:
    # Reading each open bracket to the end of the file took about 10 s.
    source = "module.exports = { f() {} };\n/*" + "exports[\n" * 60_000 + "*/\n"
    started = time.perf_counter()
    _scan(tmp_path, {"a.js": source})
    assert time.perf_counter() - started < 5
