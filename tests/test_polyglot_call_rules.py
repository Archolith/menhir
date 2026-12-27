"""Which function a call leads to in the languages that Tree-sitter reads (#1487, #1523)."""

from __future__ import annotations

from pathlib import Path

import pytest

from menhir.infrastructure.polyglot_treesitter import is_treesitter_available
from menhir.infrastructure.project_scanner import ProjectScanner, ProjectScanResult

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not is_treesitter_available(), reason="tree-sitter-language-pack not installed"),
]


def _scan(root: Path, files: dict[str, str]) -> ProjectScanResult:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return ProjectScanner().scan(root, name="demo")


def _calls(scan: ProjectScanResult, caller: str) -> set[str]:
    return {c.callee_path for c in scan.call_edges if c.caller_path == caller}


def _symbols(scan: ProjectScanResult, path: str) -> dict[str, str]:
    return {f"{s.parent}.{s.name}" if s.parent else s.name: s.kind for s in scan.symbols if s.file_path == path}


def _ts(root: Path, body: str, lib: str = "", caller: str = "use") -> set[str]:
    """What *caller* of `main.tsx` calls, with *lib* as `./lib`, by the name it has there."""
    scan = _scan(root, {"lib.tsx": lib or "export {};", "main.tsx": body})
    return {path.split("::")[1] for path in _calls(scan, f"main.tsx::{caller}")}


# --- TypeScript and JavaScript: what is stored -------------------------------------------------------


def test_functions_in_objects_and_classes_are_stored(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {"api.tsx": """
export const api = { cards: { get() {}, list: async () => {} }, size: 3 };
export const Row = memo(() => null);
export const Field = React.forwardRef<HTMLElement, Props>((props, ref) => null);
export const total = compute(3);
export const save = register({ name: "save", perform: () => {} });
export abstract class Shape { abstract area(): number; draw = () => {}; constructor() {} }
export interface Store { load(id: string): void; onChange: () => void }
export default () => null;
"""})
    assert _symbols(scan, "api.tsx") == {
        "api.cards.get": "method", "api.cards.list": "method", "Row": "function", "Field": "function",
        "save.perform": "method", "Shape": "class", "Shape.area": "method", "Shape.draw": "method",
        "Shape.constructor": "method", "Store": "class", "Store.load": "method", "default": "function",
    }


def test_a_file_can_hold_200_functions(tmp_path: Path) -> None:
    text = "".join(f"export function f{i}() {{}}\n" for i in range(201))
    scan = _scan(tmp_path, {"big.ts": text, "fits.ts": text.partition("export function f200")[0]})
    assert len(_symbols(scan, "fits.ts")) == len(_symbols(scan, "big.ts")) == 200
    assert scan.truncated_symbol_files == ["big.ts"]


# --- TypeScript and JavaScript: calls ----------------------------------------------------------------

LIB = """
export const Card = () => null;
export const ui = { Panel: () => null };
export class Base { save() {} get ready() { return check(); } }
export class Store extends Base { constructor() { super(); } load(): Item { return new Item(); } static of() {} }
export class Item { run() {} }
export function check() { return true; }
export function make(): Store { return new Store(); }
export async function open(): Promise<Store> { return new Store(); }
export const api = { cards: { get: () => 1 }, all() { return this.one(); }, one() {} };
export interface Repo { find(): Item }
"""


@pytest.mark.parametrize(
    ("body", "called"),
    [
        ("return <Card />;", {"Card"}),
        ("return <ui.Panel><Card /></ui.Panel>;", {"ui.Panel", "Card"}),
        ("return <div><span /></div>;", set()),
        ("new Store();", {"Store"}),
        ("new Store().load().run();", {"Store", "Store.load", "Item.run"}),
        ("Store.of();", {"Store.of"}),
        ("const s = new Store(); s.save();", {"Store", "Base.save"}),
        ("const s = make(); s.load();", {"make", "Store.load"}),
        ("const s = await open(); s.load();", {"open", "Store.load"}),
        ("await check<string>();", {"check"}),
        ("open().load();", {"open"}),  # a promise has no `load`
        ("api.cards.get();", {"api.cards.get"}),
        ("const { cards } = api; cards.get();", {"api.cards.get"}),
        ("const run = check; run();", {"check"}),
        ("missing.get(); other();", set()),
    ],
)
def test_what_a_call_leads_to(tmp_path: Path, body: str, called: set[str]) -> None:
    names = "Card, ui, Base, Store, Item, check, make, open, api"
    main = f'import {{ {names} }} from "./lib";\nexport async function use() {{ {body} }}\n'
    assert _ts(tmp_path, main, LIB) == called


@pytest.mark.parametrize(
    ("parameters", "body"),
    [
        ("repo: Repo", "repo.find().run();"),
        ("{ repo }: { repo: Repo }", "repo.find().run();"),
        ("props: Props", "props.repo.find().run();"),
        ("props: Props", "const { repo: r } = props; r.find().run();"),
        ("repo?: Repo | null", "repo?.find()!.run();"),
    ],
)
def test_a_written_type_says_whose_method_runs(tmp_path: Path, parameters: str, body: str) -> None:
    text = 'import type { Repo } from "./lib";\ninterface Props { repo: Repo }\n'
    assert _ts(tmp_path, f"{text}export function use({parameters}) {{ {body} }}\n", LIB) == {"Repo.find", "Item.run"}


def test_calls_inside_a_class(tmp_path: Path) -> None:
    body = """
import { Base, Store, check } from "./lib";
export class Page extends Base {
  store: Store;
  constructor(private other: Store) { super(); this.go(); }
  go = () => { this.store.load(); this.other.save(); this.save(); super.save(); check(); };
}
"""
    scan = _scan(tmp_path, {"lib.tsx": LIB, "main.tsx": body})
    assert _calls(scan, "main.tsx::Page.constructor") == {"lib.tsx::Base", "main.tsx::Page.go"}
    assert _calls(scan, "main.tsx::Page.go") == {"lib.tsx::Store.load", "lib.tsx::Base.save", "lib.tsx::check"}
    assert _calls(scan, "lib.tsx::api.all") == {"lib.tsx::api.one"}


@pytest.mark.parametrize(
    "body",
    [
        "const [check] = useState(); check();",
        "items.map((check) => check());",
        "try {} catch (check) { check(); }",
        "function check() {} check();",
    ],
)
def test_a_local_name_hides_the_one_outside(tmp_path: Path, body: str) -> None:
    assert "check" not in _ts(tmp_path, f'import {{ check }} from "./lib";\nexport function use() {{ {body} }}\n', LIB)


@pytest.mark.parametrize(
    "lib",
    [
        "const Item = () => null;\nexport const Menu = Object.assign(() => null, { Item });",
        "const Item = () => null;\nexport const Menu = () => null;\nMenu.Item = Item;",
        "const Item = () => null;\nconst parts = { Item };\nexport const Menu = { ...parts };",
    ],
)
def test_a_component_attached_to_another(tmp_path: Path, lib: str) -> None:
    body = 'import { Menu } from "./lib";\nexport function use() { return <Menu.Item />; }\n'
    assert _ts(tmp_path, body, lib) == {"Item"}


def test_a_class_that_a_method_makes_is_not_the_outer_class(tmp_path: Path) -> None:
    body = """
export class App {
  get() {}
  proxy() { return new Proxy({}, { get() {} }); }
  use(map: Map<string, string>) { map.get("x"); this.get(); }
}
"""
    scan = _scan(tmp_path, {"main.ts": body})
    assert _calls(scan, "main.ts::App.use") == {"main.ts::App.get"}
    assert set(_symbols(scan, "main.ts")) == {"App", "App.get", "App.proxy", "App.use"}


def _js(root: Path, module: str, body: str = "") -> set[str]:
    """What `use` calls of `m.js`, which it has as `m` and by the names `run` and `go`."""
    main = "const m = require('./m');\nconst { run, go } = m;\nconst { run: other } = require('./m');\n"
    scan = _scan(root, {"m.js": module, "main.js": f"{main}function use() {{ {body or 'm.run(); other();'} }}\n"})
    return {path.split("::")[1] for path in _calls(scan, "main.js::use")}


@pytest.mark.parametrize(
    ("module", "called"),
    [
        ("function run() {}\nexports.run = run;", {"run"}),
        ("function run() {}\nmodule.exports.run = run;", {"run"}),
        ("function run() {}\nmodule.exports = { run };\nmodule.exports.run = run;", {"run"}),
        ("function run() {}\nfunction b() {}\nexports.run = b;", {"b"}),
        ("exports = module.exports = { run() {} };", {"exports.run"}),
        ("module.exports = exports = { run() {} };", {"exports.run"}),
        ("exports.run = exports.go = function () {};", {"run"}),
        ("exports.run = exports.go = exports.x = void 0;\nfunction run() {}\nexports.run = run;", {"run"}),
        ("function a() {}\nexports.run = a;\nexports.run = function () {};", {"run"}),
        ("function a() {}\nexports.run = a;\nif (x) { exports.run = b; }", set()),
        ("function run() {}\nmodule.exports = create();", set()),
        ("function main() {}\nfunction run() {}\nmodule.exports = main;\nmodule.exports.run = run;", {"run"}),
        ("class Foo {}\nfunction run() {}\nexports = module.exports = Foo;\nexports.run = run;", {"run"}),
        ("function main() {}\nfunction run() {}\nmodule.exports = Object.assign(main, { run });", {"run"}),
        ("function run() {}\nmodule.exports = Object.freeze({ run });", {"run"}),
        ("class Db { run() {} }\nmodule.exports = new Db();", {"Db.run"}),
        ("function run() {}\nconst all = { run };\nmodule.exports = { ...all };", {"run"}),
        ("function run() {}\nexports.run = function () { run(); };", {"exports.run"}),
    ],
)
def test_common_js_exports(tmp_path: Path, module: str, called: set[str]) -> None:
    assert _js(tmp_path, module) == called


def test_a_function_exported_under_its_own_name_is_still_called_inside(tmp_path: Path) -> None:
    text = "function run() {}\nexports.run = run;\nfunction inside() { run(); }\n"
    assert _calls(_scan(tmp_path, {"m.js": text}), "m.js::inside") == {"m.js::run"}


def test_an_export_does_not_change_the_value_of_that_name_in_the_file(tmp_path: Path) -> None:
    text = """
class A { go() {} }
class B { go() {} }
const api = new A();
exports.api = new B();
function inside() { api.go(); }
"""
    main = "const { api } = require('./m');\nfunction use() { api.go(); }\n"
    scan = _scan(tmp_path, {"m.js": text, "main.js": main})
    assert _calls(scan, "m.js::inside") == {"m.js::A.go"}
    assert _calls(scan, "main.js::use") == {"m.js::B.go"}


@pytest.mark.parametrize(
    "body",
    [
        "let f = a; f = b; f();",
        "let f = a; [f] = o; f();",
        "let f = a; ({ f } = o); f();",
        "let f = a; ({ x: f = 1 } = o); f();",
        "let f = a; for (f of o) {} f();",
        "f(); }\nlet f: () => void = a;\nfunction set() { f = b;",
        "f(); }\nlet f = a;\n[f] = [b];\nfunction set() {",
        "o.f(); }\nconst o2 = { f: a };\nfunction set() { o2.f = b; }\nfunction more() { o2.f();",
        "api.f(); }\nconst api = { f: a };\nfunction set() { api.f = b;",
        "api.f(); }\nconst api = { f: a };\nfunction set() { api[x] = b;",
        "api.f(); }\nconst api = { f: a };\nObject.assign(api, other);\nfunction set() {",
        "api.f(); }\nconst api = Object.assign({ f: a }, other);\nfunction set() {",
        "api.f(); }\nconst api = { ...{ f: a }, ...other() };\nfunction set() {",
    ],
)
def test_a_name_that_is_set_again_is_unknown(tmp_path: Path, body: str) -> None:
    assert _ts(tmp_path, f"function a() {{}}\nfunction b() {{}}\nexport function use(o) {{ {body} }}\n") == set()


@pytest.mark.parametrize(
    "value",
    ["Object.assign({ f: a }, { f: b })", "{ ...first, ...second }", "{ ...second, ...empty }", "{ f: a };\napi.f = b"],
)
def test_the_last_value_of_a_member_wins(tmp_path: Path, value: str) -> None:
    text = "function a() {}\nfunction b() {}\nconst first = { f: a };\nconst second = { f: b };\nconst empty = {};\n"
    assert _ts(tmp_path, f"{text}const api = {value};\nexport function use() {{ api.f(); }}\n") == {"b"}


@pytest.mark.parametrize(
    "body",
    [
        "x = new A(); set() { this.x = new B(); }",
        "constructor(o) { this.x = new A(); this.x = o.x; }",
        "constructor() { this.x = new A(); } set() { if (y) { this.x = new B(); } }",
        "constructor(A) { this.x = new A(); }",
        "constructor() { const A = pick(); this.x = new A(); }",
    ],
)
def test_a_field_that_may_hold_something_else_is_unknown(tmp_path: Path, body: str) -> None:
    text = f"class A {{ go() {{}} }}\nclass B {{ go() {{}} }}\nclass S {{ {body} use() {{ this.x.go(); }} }}\n"
    assert _ts(tmp_path, text, caller="S.use") == set()


def test_overloads_that_return_different_types(tmp_path: Path) -> None:
    text = """
class A { go() {} }
class B { go() {} }
interface R { get(k: 'a'): A; get(k: 'b'): B; one(k: 'a'): A; one(k: 'b'): A }
declare function pick(k: 'a'): A;
declare function pick(k: 'b'): B;
function same(k: 'a'): A;
function same(k: any) {}
export function use(r: R) { r.get('b').go(); pick('a').go(); }
export function known(r: R) { r.one('b').go(); same('a').go(); }
"""
    assert _ts(tmp_path, text) == {"R.get"}
    assert _ts(tmp_path, text, caller="known") == {"R.one", "A.go", "same"}


def test_a_class_in_a_block_is_not_the_one_at_the_top(tmp_path: Path) -> None:
    text = """
class A { go() {} }
describe('y', () => {
  class A { stop() { this.go(); } }
  function use() { new A().go(); }
});
"""
    scan = _scan(tmp_path, {"main.ts": text})
    assert not _calls(scan, "main.ts::use") and not _calls(scan, "main.ts::A.stop")


def test_common_js_that_passes_a_module_on(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "impl.js": "exports.run = function () {};\n",
        "index.js": "module.exports = require('./impl');\n",
        "a.js": "module.exports = require('./b');\n", "b.js": "module.exports = require('./a');\n",
        "main.js": "const m = require('./index');\nconst { run } = require('./index');\nconst a = require('./a');\n"
                   "function use() { m.run(); a.run(); }\nfunction other() { run(); }\n",
    })
    assert _calls(scan, "main.js::use") == _calls(scan, "main.js::other") == {"impl.js::run"}


def test_functions_in_class_fields(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {"main.ts": """
function persist() {}
class C {
  save = debounce(() => { persist(); this.end(); }, 500);
  effect = createEffect(() => persist());
  files = new Files({ async store() { persist(); } });
  [Symbol.iterator]() { persist(); this.save(); }
  end() {}
}
"""})
    assert _calls(scan, "main.ts::C.save") == {"main.ts::persist", "main.ts::C.end"}
    assert _calls(scan, "main.ts::C.effect") == {"main.ts::persist"}
    assert _calls(scan, "main.ts::C.[Symbol.iterator]") == {"main.ts::persist", "main.ts::C.save"}
    assert "store" in _symbols(scan, "main.ts")


@pytest.mark.parametrize("body", ["cls => class Tracker extends cls", "function (cls) { return class Tracker extends cls"])
def test_a_class_that_an_exported_function_makes(tmp_path: Path, body: str) -> None:
    end = "" if "=>" in body else "}"
    scan = _scan(tmp_path, {"m.js": f"module.exports = {body} {{ add() {{ this.make(); }} make() {{}} }}{end}\n"})
    assert {"exports", "Tracker", "Tracker.add", "Tracker.make"} == set(_symbols(scan, "m.js"))
    assert _calls(scan, "m.js::Tracker.add") == {"m.js::Tracker.make"}


def test_a_value_made_with_a_callback(tmp_path: Path) -> None:
    text = """
class Client { query() {} }
function create(make: () => string): Client { return new Client(); }
const typed: Client = outside(() => 'x');
const made = create(() => 'x');
interface Hook { (name: string): void }
const hook: Hook = outside(() => { made.query(); });
export function use() { typed.query(); }
export function other() { made.query(); hook(); }
"""
    assert _ts(tmp_path, text) == {"Client.query"}
    assert _ts(tmp_path, text, caller="other") == {"Client.query", "hook"}


def test_a_type_parameter_hides_a_class_only_where_it_holds(tmp_path: Path) -> None:
    text = """
class Item { run() {} }
class Box<Item> { v: Item; use() { this.v.run(); } }
export function use(i: Item) { i.run(); }
export function other<Item>(i: Item) { i.run(); }
"""
    assert _ts(tmp_path, text) == {"Item.run"}
    assert _ts(tmp_path, text, caller="other") == _ts(tmp_path, text, caller="Box.use") == set()


@pytest.mark.parametrize("text", ["type Icon = " + " | ".join(f"'i{n}'" for n in range(1500)) + ";", "cli" + ".opt(1)" * 2000 + ";", 'export const s = "x"' + ' + "x"' * 3000 + ";"])
def test_a_long_expression_does_not_stop_the_scan(tmp_path: Path, text: str) -> None:
    assert "run" in _symbols(_scan(tmp_path, {"main.ts": f"{text}\nexport function run() {{}}\n"}), "main.ts")


def test_methods_of_an_object_without_a_name(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {"m.js": """
function helper() {}
app.use({ go() { helper(); } });
module.exports = wrap({ run() { helper(); } });
export const routes = [{ load() { helper(); } }];
"""})
    assert {"go", "exports.run", "load"} <= set(_symbols(scan, "m.js"))
    assert _calls(scan, "m.js::go") == _calls(scan, "m.js::load") == {"m.js::helper"}


def test_static_and_instance_methods_of_one_name(tmp_path: Path) -> None:
    body = """
class B { go() {} }
class A { static make(): B { return new B(); } make(): A { return this; } go() {} }
class C extends A { static make() { return super.make(); } go() { super.go(); } }
export function use(a: A) { A.make().go(); }
export function other(a: A) { a.make().go(); }
"""
    scan = _scan(tmp_path, {"main.ts": body})
    assert _calls(scan, "main.ts::use") == {"main.ts::A.make", "main.ts::B.go"}
    assert _calls(scan, "main.ts::other") == {"main.ts::A.make", "main.ts::A.go"}
    assert _calls(scan, "main.ts::C.make") == {"main.ts::A.make"}
    assert _calls(scan, "main.ts::C.go") == {"main.ts::A.go"}


def test_this_in_a_static_field_is_the_class(tmp_path: Path) -> None:
    body = "class A { static lock = new L(); static run = () => { this.lock.go(); A.lock.go(); }; }\nclass L { go() {} }\n"
    assert _calls(_scan(tmp_path, {"main.ts": body}), "main.ts::A.run") == {"main.ts::L.go"}


def test_a_component_wrapped_by_name(tmp_path: Path) -> None:
    lib = "const Card = () => null;\nexport default React.memo(Card);\nexport const Row = memo(Card);\n"
    body = 'import Card, { Row } from "./lib";\nexport function use() { return <><Card /><Row /></>; }\n'
    scan = _scan(tmp_path, {"lib.tsx": lib, "main.tsx": body})
    assert _calls(scan, "main.tsx::use") == {"lib.tsx::default", "lib.tsx::Row"}
    assert _calls(scan, "lib.tsx::default") == _calls(scan, "lib.tsx::Row") == {"lib.tsx::Card"}


# --- Go ----------------------------------------------------------------------------------------------

GO = {
    "go.mod": "module example.com/app\n",
    "store/a.go": "package store\n\ntype Store struct{ next *Store }\n\nfunc Open() *Store { return create() }\n",
    "store/b.go": "package store\n\nfunc create() *Store { return &Store{} }\n\n"
                  "func (s *Store) Load() { s.save() }\n",
    "store/c.go": "package store\n\nfunc (s *Store) save() { s.next.Load() }\n\n"
                  "type Loader interface{ Load() }\n",
    "store/a_test.go": "package store_test\n\nfunc create() {}\n",
}


def _go(root: Path, body: str, imports: str = '"example.com/app/store"') -> set[str]:
    main = f"package main\n\nimport {imports}\n\nfunc Open() {{}}\n\n{body}\n"
    return _calls(_scan(root, {**GO, "main.go": main}), "main.go::use")


def test_go_files_of_one_package_call_each_other(tmp_path: Path) -> None:
    scan = _scan(tmp_path, GO)
    assert _calls(scan, "store/a.go::Open") == {"store/b.go::create"}
    assert _calls(scan, "store/b.go::Store.Load") == {"store/c.go::Store.save"}
    assert _calls(scan, "store/c.go::Store.save") == {"store/b.go::Store.Load"}


@pytest.mark.parametrize(
    ("body", "called"),
    [
        ("func use() { store.Open() }", {"store/a.go::Open"}),
        ("func use() { Open() }", {"main.go::Open"}),
        ("func use() { create() }", set()),  # imported packages do not give bare names
        ("func use(s *store.Store) { s.Load() }", {"store/b.go::Store.Load"}),
        ("func use(l store.Loader) { l.Load() }", {"store/c.go::Loader.Load"}),
        ("func use() { s := &store.Store{}; s.Load() }", {"store/b.go::Store.Load"}),
        ("func use() { Open := pick(); Open() }", set()),
        ("func use(s http.Store) { s.Load() }", set()),
        ("func use(store thing) { store.Open() }", set()),
        ("func other(s *store.Store) {}\n\nfunc use(s thing) { s.Load() }", set()),
    ],
)
def test_go_calls_into_another_package(tmp_path: Path, body: str, called: set[str]) -> None:
    assert _go(tmp_path, body) == called


def test_a_go_type_from_a_dot_import(tmp_path: Path) -> None:
    text = 'package store_test\n\nimport . "example.com/app/store"\n\nfunc use(s *Store) { s.Load() }\n'
    scan = _scan(tmp_path, {**GO, "store/b_test.go": text})
    assert _calls(scan, "store/b_test.go::use") == {"store/b.go::Store.Load"}


def test_a_go_method_with_one_body_per_platform(tmp_path: Path) -> None:
    files = {"go.mod": "module example.com/app\n", "s.go": "package app\n\ntype S struct{}\n\nfunc use(s S) { s.Do() }\n"}
    for system in ("linux", "windows"):
        text = "package app\n\nfunc (s *S) Do() {}\n\nfunc (s *S) Run(o *S) { s.Do(); o.Do() }\n"
        files[f"s_{system}.go"] = text
    scan = _scan(tmp_path, files)
    assert _calls(scan, "s_windows.go::S.Run") == {"s_windows.go::S.Do"}
    assert not _calls(scan, "s.go::use")


def test_a_go_package_named_unlike_its_folder(tmp_path: Path) -> None:
    files = {
        "go.mod": "module example.com/app\n",
        "client/v2/a.go": "package client\n\nfunc Dial() {}\n",
        "main.go": 'package main\n\nimport "example.com/app/client/v2"\n\nfunc use() { client.Dial() }\n',
    }
    assert _calls(_scan(tmp_path, files), "main.go::use") == {"client/v2/a.go::Dial"}


# --- Java, Kotlin, C++ and Rust ----------------------------------------------------------------------


def test_java_classes_of_one_package_and_constructors(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "src/main/java/app/Ledger.java": "package app;\nclass Ledger { Ledger() {} void add() {} }\n",
        "src/main/java/app/Store.java": "package app;\ninterface Store { void save(); }\n",
        "src/main/java/other/Ledger.java": "package other;\nclass Ledger { void add() {} }\n",
        "src/test/java/app/LedgerTest.java": (
            "package app;\nclass LedgerTest {\n"
            "  void test(Store store) { Ledger ledger = new Ledger(); ledger.add(); store.save(); }\n"
            "  void other(String ledger) { ledger.add(); }\n}\n"
        ),
    })
    main = "src/main/java/app"
    assert _calls(scan, "src/test/java/app/LedgerTest.java::LedgerTest.test") == {
        f"{main}/Ledger.java::Ledger", f"{main}/Ledger.java::Ledger.add", f"{main}/Store.java::Store.save",
    }
    assert not _calls(scan, "src/test/java/app/LedgerTest.java::LedgerTest.other")
    assert _symbols(scan, f"{main}/Ledger.java")["Ledger.Ledger"] == "method"


def test_nested_classes_are_made(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "app/A.java": "package app;\nclass A { static class In {} void use() { new In(); } }\n",
        "app/B.java": "package app;\nclass B { void use() { new A.In(); } void none() { new In(); } }\n",
    })
    assert _calls(scan, "app/A.java::A.use") == _calls(scan, "app/B.java::B.use") == {"app/A.java::A.In"}
    assert not _calls(scan, "app/B.java::B.none")


def test_a_nested_class_and_one_of_the_same_name(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "app/A.java": "package app;\nclass A { static class In {} class Deep { void use() { new In(); new A.In(); } } }\n"
                      "class In {}\nclass C { void use() { new In(); } }\n",
        "app/A.kt": "package k\nclass A { class In\n fun use() { In() } }\nclass In\nfun use() { In() }\n",
        "b/B.java": "package b;\nimport app.A.In;\nclass B { void use() { new In(); } }\n",
        "c/C.java": "package c;\nclass X { static class In {} }\nclass Y { void use() { new In(); } }\n",
    })
    assert _calls(scan, "app/A.java::Deep.use") == {"app/A.java::A.In"}
    assert _calls(scan, "app/A.java::C.use") == {"app/A.java::In"}
    assert _calls(scan, "app/A.kt::A.use") == {"app/A.kt::A.In"}
    assert _calls(scan, "app/A.kt::use") == {"app/A.kt::In"}
    assert not _calls(scan, "c/C.java::Y.use")


def test_kotlin_constructors_and_functions_of_one_package(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {
        "a/Ledger.kt": "package app\nclass Ledger { fun add() {} }\nfun audit() {}\n",
        "b/Main.kt": "package app\nfun use(ledger: Ledger) { Ledger(); ledger.add(); audit() }\n"
                     "fun run(audit: () -> Unit) { audit() }\n",
        "c/Main.kt": "package other\nfun use(ledger: Ledger) { Ledger(); ledger.add(); audit() }\n",
    })
    assert _calls(scan, "b/Main.kt::use") == {
        "a/Ledger.kt::Ledger", "a/Ledger.kt::Ledger.add", "a/Ledger.kt::audit",
    }
    assert not _calls(scan, "b/Main.kt::run")
    assert not _calls(scan, "c/Main.kt::use")


def test_cpp_new_is_a_call_of_the_class(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {"main.cpp": "class Ledger { public: void add() {} };\nvoid use() { new Ledger(); }\n"})
    assert _calls(scan, "main.cpp::use") == {"main.cpp::Ledger"}


def test_rust_trait_methods_are_stored_and_called(tmp_path: Path) -> None:
    scan = _scan(tmp_path, {"src/lib.rs": (
        "pub trait Store { fn load(&self); fn twice(&self) { self.load(); } }\n"
        "pub fn run(store: &dyn Store) { store.load(); }\n"
    )})
    assert {"Store.load", "Store.twice"} <= set(_symbols(scan, "src/lib.rs"))
    assert _calls(scan, "src/lib.rs::Store.twice") == {"src/lib.rs::Store.load"}
