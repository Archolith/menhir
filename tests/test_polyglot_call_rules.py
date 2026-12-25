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


# --- Go ----------------------------------------------------------------------------------------------

GO = {
    "go.mod": "module example.com/app\n",
    "store/a.go": "package store\n\ntype Store struct{}\n\nfunc Open() *Store { return create() }\n",
    "store/b.go": "package store\n\nfunc create() *Store { return &Store{} }\n\n"
                  "func (s *Store) Load() { s.save() }\n",
    "store/c.go": "package store\n\nfunc (s *Store) save() { s.next.Load() }\n\n"
                  "type list struct{ next *Store }\n\ntype Loader interface{ Load() }\n",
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
