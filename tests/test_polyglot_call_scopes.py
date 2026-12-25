"""Call-scope resolution cases for the polyglot Tree-sitter scanner.

Each case maps a case name to (files, expected call edges "caller>callee").
"""

from __future__ import annotations

from pathlib import Path

import pytest

from menhir.infrastructure.polyglot_treesitter import is_treesitter_available
from menhir.infrastructure.project_scanner import ProjectScanner

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not is_treesitter_available(), reason="tree-sitter-language-pack not installed"),
]

CARGO = {"Cargo.toml": '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n'}
GO = {"go.mod": "module ex.com/d\n\ngo 1.22\n"}
KT = {"build.gradle.kts": "// g\n"}
JV = {"pom.xml": "<project/>"}
TS = {"package.json": "{}"}
STORE_GO = {"store/store.go": "package store\n\ntype Store struct{}\n\nfunc New() *Store { return &Store{} }\n\nfunc (s *Store) Get(id int) int { return id }\n"}
CLIENT_TS = {"src/client.ts": "export class ApiClient {\n  get(id: string) { return id; }\n}\n"}
REPO_J = {"src/com/x/OrderRepo.java": "package com.x;\npublic class OrderRepo {\n  public void save(String o) {}\n}\n"}
REPO_K = {"src/com/x/OrderRepo.kt": "package com.x\n\nclass OrderRepo {\n    fun save(o: String) {}\n}\n"}
J = "src/"

CASES = {
    # --- closures over an enclosing typed parameter
    "clos_ts_arrow_param": ({**TS, **CLIENT_TS, "src/load.ts": "import { ApiClient } from './client';\nexport function load(client: ApiClient, ids: string[]) {\n  return ids.map((id) => client.get(id));\n}\n"},
                            ["src/load.ts::load>src/client.ts::ApiClient.get"]),
    "clos_ts_untyped_arrow": ({**TS, **CLIENT_TS, "src/load.ts": "import { ApiClient } from './client';\nexport const load = async (client: ApiClient, ids: string[]) => {\n  return Promise.all(ids.map(async id => { return client.get(id); }));\n};\n"},
                              ["src/load.ts::load>src/client.ts::ApiClient.get"]),
    "clos_java_lambda": ({**JV, **REPO_J, "src/com/y/Svc.java": "package com.y;\nimport com.x.OrderRepo;\nimport java.util.List;\npublic class Svc {\n  public void saveAll(OrderRepo repo, List<String> orders) {\n    orders.forEach(o -> repo.save(o));\n  }\n}\n"},
                         ["src/com/y/Svc.java::Svc.saveAll>src/com/x/OrderRepo.java::OrderRepo.save"]),
    "clos_java_local_in_lambda": ({**JV, **REPO_J, "src/com/y/Svc.java": "package com.y;\nimport com.x.OrderRepo;\nimport java.util.List;\npublic class Svc {\n  public void saveAll(List<String> orders) {\n    OrderRepo repo = new OrderRepo();\n    orders.stream().filter(o -> !o.isEmpty()).forEach(o -> { repo.save(o); });\n  }\n}\n"},
                                  ["src/com/y/Svc.java::Svc.saveAll>src/com/x/OrderRepo.java::OrderRepo.save"]),
    "clos_java_field_in_lambda": ({**JV, **REPO_J, "src/com/y/Svc.java": "package com.y;\nimport com.x.OrderRepo;\nimport java.util.List;\npublic class Svc {\n  private final OrderRepo repo = new OrderRepo();\n  public void saveAll(List<String> orders) {\n    orders.forEach(o -> repo.save(o));\n  }\n}\n"},
                                  ["src/com/y/Svc.java::Svc.saveAll>src/com/x/OrderRepo.java::OrderRepo.save"]),
    "clos_kt_lambda": ({**KT, **REPO_K, "src/com/y/Svc.kt": "package com.y\n\nimport com.x.OrderRepo\n\nclass Svc {\n    fun saveAll(repo: OrderRepo, orders: List<String>) {\n        orders.forEach { repo.save(it) }\n    }\n}\n"},
                       ["src/com/y/Svc.kt::Svc.saveAll>src/com/x/OrderRepo.kt::OrderRepo.save"]),
    "clos_kt_coroutine": ({**KT, **REPO_K, "src/com/y/Svc.kt": "package com.y\n\nimport com.x.OrderRepo\n\nsuspend fun saveAll(repo: OrderRepo, o: String) = withContext(Dispatchers.IO) {\n    repo.save(o)\n}\n"},
                          ["src/com/y/Svc.kt::saveAll>src/com/x/OrderRepo.kt::OrderRepo.save"]),
    "clos_go_handler": ({**GO, **STORE_GO, "api/api.go": "package api\n\nimport (\n\t\"net/http\"\n\n\t\"ex.com/d/store\"\n)\n\nfunc GetHandler(st *store.Store) http.HandlerFunc {\n\treturn func(w http.ResponseWriter, r *http.Request) {\n\t\tst.Get(1)\n\t}\n}\n"},
                        ["api/api.go::GetHandler>store/store.go::Store.Get"]),
    "clos_go_goroutine": ({**GO, **STORE_GO, "api/api.go": "package api\n\nimport \"ex.com/d/store\"\n\nfunc Run() {\n\tvar st *store.Store = store.New()\n\tgo func() { st.Get(1) }()\n}\n"},
                          ["api/api.go::Run>store/store.go::New", "api/api.go::Run>store/store.go::Store.Get"]),
    "clos_go_param_shadows_pkg": ({**GO, "store/store.go": "package store\n\ntype Store struct{}\n\nfunc (s *Store) Open() int { return 1 }\n\nfunc Open() int { return 2 }\n", "api/api.go": "package api\n\nimport \"ex.com/d/store\"\n\nfunc Run(store *store.Store) {\n\tgo func() { store.Open() }()\n}\n"},
                                  ["api/api.go::Run>store/store.go::Store.Open"]),
    "clos_ts_param_shadow": ({**TS, "src/a.ts": "export function format(x: any) { return x; }\n", "src/m.ts": "import { format } from './a';\nexport const y = format;\nexport function go(format: (x: any) => any, xs: any[]) { return xs.map((x) => format(x)); }\n"},
                             []),
    "clos_cpp_lambda": ({"repo.hpp": "class Repo {\npublic:\n  void save(int x) {}\n};\n", "svc.cpp": "#include \"repo.hpp\"\n#include <vector>\nvoid saveAll(Repo& repo, std::vector<int>& xs) {\n  std::for_each(xs.begin(), xs.end(), [&](int x) { repo.save(x); });\n}\n"},
                        ["svc.cpp::saveAll>repo.hpp::Repo.save"]),
    "clos_rust": ({**CARGO, "src/lib.rs": "pub mod store;\npub mod svc;\n", "src/store.rs": "pub struct Store;\nimpl Store { pub fn save(&self, x: u32) {} }\n", "src/svc.rs": "use crate::store::Store;\npub fn save_all(store: &Store, xs: &[u32]) { xs.iter().for_each(|x| store.save(*x)); }\n"},
                  ["src/svc.rs::save_all>src/store.rs::Store.save"]),
    "js_require_fn_local_external": ({**TS, "lib/y.js": "function parse(s) { return s; }\nfunction a(s) { const { parse } = require('url'); return parse(s); }\nfunction b(s) { return parse(s); }\n"},
                                     ["lib/y.js::b>lib/y.js::parse"]),
    "js_require_fn_local_two": ({**TS, "lib/p.js": "function run() {}\nmodule.exports = { run };\n", "lib/q.js": "function run() {}\nmodule.exports = { run };\n", "lib/y.js": "function a() { const { run } = require('./p'); run(); }\nfunction b() { const { run } = require('./q'); run(); }\n"},
                                ["lib/y.js::a>lib/p.js::run", "lib/y.js::b>lib/q.js::run"]),
    "js_require_destructure": ({**TS, "lib/x.js": "function foo() {}\nmodule.exports = { foo };\n", "lib/y.js": "const { foo } = require('./x');\nfunction run() { foo(); }\n"},
                               ["lib/y.js::run>lib/x.js::foo"]),
    "js_param_shadow": ({**TS, "src/a.js": "export function format() {}\n", "src/m.js": "import { format } from './a.js';\nexport { format };\nexport function go(format) { format(1); }\n"}, []),
    "js_arrow_param_shadow": ({**TS, "src/a.js": "export function format() {}\n", "src/m.js": "import { format } from './a.js';\nexport { format };\nexport const go = format => format(1);\n"}, []),
    "ts_destructured_param_shadow": ({**TS, "src/a.ts": "export function save() {}\n", "src/m.tsx": "import { save } from './a';\nexport { save };\nexport function Form({ save }: Props) { save(); }\n"}, []),
    "ts_local_shadow": ({**TS, "src/a.ts": "export function save() {}\n", "src/m.ts": "import { save } from './a';\nexport { save };\nexport function go(o: any) { const save = o.save; save(); }\n"}, []),
    "ts_fn_type_param_name": ({**TS, "src/a.ts": "export function format(x: string) { return x; }\n", "src/m.ts": "import { format } from './a';\nexport function go(cb: (format: string) => void) { cb(format('x')); }\n"},
                              ["src/m.ts::go>src/a.ts::format"]),
    "ts_this_field_vs_param": ({**TS, "src/t.ts": "export class Repo { save() {} }\nexport class Dto { save() {} }\n", "src/m.ts": "import { Repo, Dto } from './t';\nexport class M {\n  private item: Repo;\n  go(item: Dto) { this.item.save(); }\n}\n"},
                               ["src/m.ts::M.go>src/t.ts::Repo.save"]),
    "ts_ns_logger_with_field": ({**TS, "src/logger.ts": "export class Logger { info(m: string) {} }\nexport function info(m: string) {}\n", "src/y.ts": "import * as logger from './logger';\nexport class Y {\n  private logger: logger.Logger;\n  run() { logger.info('x'); }\n}\n"},
                                ["src/y.ts::Y.run>src/logger.ts::info"]),
    # --- member chains
    "java_this_field_vs_param": ({**JV, J + "x/T.java": "package x;\npublic class T { public void close() {} }\n", J + "x/U.java": "package x;\npublic class U { public void close() {} }\n", J + "y/Svc.java": "package y;\nimport x.T;\nimport x.U;\npublic class Svc {\n  private T res;\n  public void swap(U res) { this.res.close(); }\n}\n"}, ["src/y/Svc.java::Svc.swap>src/x/T.java::T.close"]),
    "java_this_field": ({**JV, J + "x/T.java": "package x;\npublic class T { public void close() {} }\n", J + "y/Svc.java": "package y;\nimport x.T;\npublic class Svc {\n  private T res;\n  public void swap() { this.res.close(); }\n}\n"}, ["src/y/Svc.java::Svc.swap>src/x/T.java::T.close"]),
    "java_anon_class": ({**JV, J + "x/Repo.java": "package x;\npublic class Repo { public void save() {} }\n", J + "y/S.java": "package y;\nimport x.Repo;\npublic class S { public Runnable go(Repo repo) { return new Runnable() { public void run() { repo.save(); } }; } }\n"}, ["src/y/S.java::S.go>src/x/Repo.java::Repo.save"]),
    # --- Kotlin
    "kt_local_fun": ({**KT, J + "a/A.kt": "package a\n\nfun check(s: String) = s\n", J + "a/B.kt": "package a\n\nfun useB() {\n    fun check(s: String) = s\n    check(\"b\")\n}\n"}, []),
    "kt_primary_ctor_val": ({**KT, J + "x/Repo.kt": "package x\n\nclass Repo {\n    fun save() {}\n}\n", J + "y/S.kt": "package y\n\nimport x.Repo\n\nclass S(private val repo: Repo) {\n    fun go() { listOf(1).forEach { repo.save() } }\n}\n"}, ["src/y/S.kt::S.go>src/x/Repo.kt::Repo.save"]),
    "kt_invokable_lambda_param_named": ({**KT, J + "a/A.kt": "package a\n\nfun load(id: Int) {}\n", J + "b/B.kt": "package b\n\nimport a.load\n\nfun go(ids: List<Int>, onDone: () -> Unit) {\n    ids.forEach { id -> load(id) }\n}\n"}, ["src/b/B.kt::go>src/a/A.kt::load"]),
    "kt_invokable_shadow_in_lambda": ({**KT, J + "a/A.kt": "package a\n\nfun load(id: Int) {}\n", J + "b/B.kt": "package b\n\nimport a.load\n\nfun go(ids: List<Int>, load: (Int) -> Unit) {\n    ids.forEach { load(it) }\n}\n"}, []),
    # --- Go
    "go_field_vs_pkg_func": ({**GO, "log/log.go": "package log\n\ntype Logger struct{}\n\nfunc (l *Logger) Info(m string) {}\n\nfunc Info(m string) {}\n", "api/api.go": "package api\n\nimport \"ex.com/d/log\"\n\ntype Server struct {\n\tlog *log.Logger\n}\n\nfunc Boot() {\n\tlog.Info(\"boot\")\n}\n"}, ["api/api.go::Boot>log/log.go::Info"]),
    "go_local_shadow_pkg": ({**GO, "store/store.go": "package store\n\ntype Store struct{}\n\nfunc New() *Store { return nil }\n\nfunc Get() {}\n\nfunc (s *Store) Get() {}\n", "api/api.go": "package api\n\nimport \"ex.com/d/store\"\n\nfunc Run() {\n\tstore := store.New()\n\tstore.Get()\n}\n"}, ["api/api.go::Run>store/store.go::New"]),
    "go_multi_name_param": ({**GO, "store/store.go": "package store\n\ntype Store struct{}\n\nfunc Get() {}\n\nfunc (s *Store) Get() {}\n", "api/api.go": "package api\n\nimport \"ex.com/d/store\"\n\nfunc Run(a, store *store.Store) {\n\tstore.Get()\n}\n"}, ["api/api.go::Run>store/store.go::Store.Get"]),
    "go_test_subtest": ({**GO, "store/store.go": "package store\n\ntype Store struct{}\n\nfunc New() *Store { return nil }\n\nfunc (s *Store) Get() {}\n", "store/store_test.go": "package store\n\nimport \"testing\"\n\nfunc TestGet(t *testing.T) {\n\tvar s *Store = New()\n\tt.Run(\"a\", func(t *testing.T) { s.Get() })\n}\n"}, ["store/store_test.go::TestGet>store/store.go::New", "store/store_test.go::TestGet>store/store.go::Store.Get"]),
    "c_fnptr_param": ({"u.h": "int cmp(int a, int b);\n", "u.c": "#include \"u.h\"\nint cmp(int a, int b) { return a - b; }\n", "m.c": "#include \"u.h\"\nint run(int (*cmp)(int, int)) { return cmp(1, 2); }\n"}, []),
    "cpp_member": ({"a.hpp": "class A {\npublic:\n  void f();\n};\n", "a.cpp": "#include \"a.hpp\"\nvoid A::f() {}\n", "b.cpp": "#include \"a.hpp\"\nclass B {\n  A* a_;\n  A v_;\n  void g() { a_->f(); }\n  void h() { this->v_.f(); }\n};\n"}, ["b.cpp::B.g>a.cpp::A.f", "b.cpp::B.h>a.cpp::A.f"]),
    # --- Go/Kotlin package-level lookup and closures
    "go_local_closure_name": ({**GO, "app/util.go": "package app\n\nfunc cleanup() {}\n", "app/run.go": "package app\n\nfunc Run() {\n\tcleanup := func() {}\n\tcleanup()\n}\n"}, []),
    "go_func_param_in_closure": ({**GO, "app/util.go": "package app\n\nfunc handle(s string) {}\n", "app/run.go": "package app\n\nfunc Each(xs []string, handle func(string)) {\n\tgo func() {\n\t\tfor _, x := range xs {\n\t\t\thandle(x)\n\t\t}\n\t}()\n}\n"}, []),
    "go_func_param_direct": ({**GO, "app/util.go": "package app\n\nfunc handle(s string) {}\n", "app/run.go": "package app\n\nfunc Each(xs []string, handle func(string)) {\n\thandle(xs[0])\n}\n"}, []),
    "go_second_param_name": ({**GO, "app/util.go": "package app\n\nfunc after() {}\n", "app/run.go": "package app\n\nfunc Each(before, after func()) {\n\tbefore()\n\tafter()\n}\n"}, []),
    "go_struct_field_store": ({**GO, **STORE_GO, "api/api.go": "package api\n\nimport \"ex.com/d/store\"\n\ntype Server struct {\n\tstore *store.Store\n}\n\nfunc NewServer() *Server { return &Server{store: store.New()} }\n\nfunc (s *Server) Get() int { return s.store.Get(1) }\n"}, ["api/api.go::NewServer>store/store.go::New", "api/api.go::Server.Get>store/store.go::Store.Get"]),
    "go_field_param_same_name": ({**GO, "a/a.go": "package a\n\ntype A struct{}\n\nfunc (x *A) Close() {}\n\ntype B struct{}\n\nfunc (x *B) Close() {}\n", "api/api.go": "package api\n\nimport \"ex.com/d/a\"\n\ntype S struct {\n\tconn *a.A\n}\n\nfunc (s *S) Swap(conn *a.B) { s.conn.Close() }\n"}, ["api/api.go::S.Swap>a/a.go::A.Close"]),
    "kt_local_lambda_name": ({**KT, J + "a/U.kt": "package a\n\nfun refresh() {}\n", J + "a/R.kt": "package a\n\nfun run() {\n    val refresh = { println(1) }\n    refresh()\n}\n"}, []),
    "ts_express_handler": ({**TS, "src/svc.ts": "export class OrderService { create() {} }\n", "src/r.ts": "import { OrderService } from './svc';\nexport function registerRoutes(app: any, svc: OrderService) {\n  app.post('/orders', async (req: any, res: any) => {\n    res.json(await svc.create());\n  });\n}\n"}, ["src/r.ts::registerRoutes>src/svc.ts::OrderService.create"]),
    "ts_field_in_arrow": ({**TS, "src/svc.ts": "export class OrderService { create() {} }\n", "src/r.ts": "import { OrderService } from './svc';\nexport class R {\n  constructor(private svc: OrderService) {}\n  go(xs: any[]) { xs.forEach((x) => this.svc.create()); }\n}\n"}, ["src/r.ts::R.go>src/svc.ts::OrderService.create"]),
    "ts_local_typed_in_cb": ({**TS, "src/svc.ts": "export class OrderService { create() {} }\n", "src/r.test.ts": "import { OrderService } from './svc';\nexport function suite() {\n  let svc: OrderService;\n  it('x', () => { svc.create(); });\n}\n"}, ["src/r.test.ts::suite>src/svc.ts::OrderService.create"]),
    "java_builder_lambda_field_this": ({**JV, J + "x/A.java": "package x;\npublic class A { public void f() {} }\n", J + "y/S.java": "package y;\nimport x.A;\npublic class S {\n  private final A a;\n  S(A a) { this.a = a; }\n  public Runnable go() { return () -> this.a.f(); }\n}\n"}, ["src/y/S.java::S.go>src/x/A.java::A.f"]),
    "java_try_resource_lambda": ({**JV, J + "x/A.java": "package x;\npublic class A { public void f() {} }\n", J + "y/S.java": "package y;\nimport x.A;\nimport java.util.concurrent.ExecutorService;\npublic class S {\n  public void go(ExecutorService ex, A a) { ex.submit(() -> { a.f(); }); }\n}\n"}, ["src/y/S.java::S.go>src/x/A.java::A.f"]),
    "rust_macro_closure_thread": ({**CARGO, "src/lib.rs": "pub mod a;\npub mod b;\n", "src/a.rs": "pub fn work() {}\n", "src/b.rs": "pub fn run() { std::thread::spawn(move || { crate::a::work(); }); }\n"}, ["src/b.rs::run>src/a.rs::work"]),
    "rust_generic_arc_param": ({**CARGO, "src/lib.rs": "pub mod a;\npub mod b;\n", "src/a.rs": "pub struct A;\nimpl A { pub fn go(&self) {} }\n", "src/b.rs": "use crate::a::A;\npub fn run(x: &mut A) { x.go(); }\npub fn run2(x: A) { let y: A = x; { y.go(); } }\n"}, ["src/b.rs::run2>src/a.rs::A.go", "src/b.rs::run>src/a.rs::A.go"]),
    "rust_nested_fn_outer_local": ({**CARGO, "src/lib.rs": "pub mod a;\npub mod b;\n", "src/a.rs": "pub struct A;\nimpl A {\n    pub fn go(&self) {}\n}\n", "src/b.rs": "use crate::a::A;\n\npub fn run() {\n    let x: A = A;\n    fn inner() {\n        x.go();\n    }\n}\n"},
                                  []),
    "rust_closure_outer_local": ({**CARGO, "src/lib.rs": "pub mod a;\npub mod b;\n", "src/a.rs": "pub struct A;\nimpl A {\n    pub fn go(&self) {}\n}\n", "src/b.rs": "use crate::a::A;\n\npub fn run() {\n    let x: A = A;\n    let f = || {\n        x.go();\n    };\n}\n"},
                                 ["src/b.rs::run>src/a.rs::A.go"]),
    # --- typed loop / catch / pattern bindings
    "cpp_range_for_typed": ({
        "it.h": "class item {\npublic:\n  bool has_var( int k );\n};\n",
        "it.cpp": "#include \"it.h\"\nbool item::has_var( int k ) { return k; }\n",
        "mon.cpp": "#include \"it.h\"\nvoid dump( std::vector<item> &items ) {\n  for( const item &it : items ) {\n    it.has_var( 1 );\n  }\n}\n"}, ["mon.cpp::dump>it.cpp::item.has_var"]),
    "cpp_local_typed": ({
        "it.h": "class item {\npublic:\n  bool has_var( int k );\n};\n",
        "it.cpp": "#include \"it.h\"\nbool item::has_var( int k ) { return k; }\n",
        "mon.cpp": "#include \"it.h\"\nvoid dump() {\n  item it( 3 );\n  it.has_var( 1 );\n  item b = make();\n  b.has_var( 2 );\n}\n"}, ["mon.cpp::dump>it.cpp::item.has_var"]),
    "java_enhanced_for_typed": ({
        "pom.xml": "<project></project>\n",
        "src/x/Item.java": "package x;\npublic class Item { public void f() {} }\n",
        "src/y/S.java": "package y;\nimport x.Item;\nimport java.util.List;\npublic class S {\n  void go(List<Item> xs) { for (Item i : xs) { i.f(); } }\n}\n"}, ["src/y/S.java::S.go>src/x/Item.java::Item.f"]),
    "java_catch_resource_typed": ({
        "pom.xml": "<project></project>\n",
        "src/x/Conn.java": "package x;\npublic class Conn implements AutoCloseable { public void send() {} public void close() {} }\n",
        "src/y/S.java": "package y;\nimport x.Conn;\npublic class S {\n  void go() { try (Conn c = new Conn()) { c.send(); } }\n}\n"}, ["src/y/S.java::S.go>src/x/Conn.java::Conn.send"]),
    "java_instanceof_pattern": ({
        "pom.xml": "<project></project>\n",
        "src/x/Item.java": "package x;\npublic class Item { public void f() {} }\n",
        "src/y/S.java": "package y;\nimport x.Item;\npublic class S {\n  void go(Object o) { if (o instanceof Item i) { i.f(); } }\n}\n"}, ["src/y/S.java::S.go>src/x/Item.java::Item.f"]),
    "java_catch_typed": ({
        "pom.xml": "<project></project>\n",
        "src/x/ApiError.java": "package x;\npublic class ApiError extends Exception { public int code() { return 1; } }\n",
        "src/y/S.java": "package y;\nimport x.ApiError;\npublic class S {\n  int go() { try { run(); } catch (ApiError e) { return e.code(); } return 0; }\n  void run() throws ApiError {}\n}\n"},
        ["src/y/S.java::S.go>src/x/ApiError.java::ApiError.code", "src/y/S.java::S.go>src/y/S.java::S.run"]),
    "go_var_block_typed": ({**GO,
        "store/s.go": "package store\n\ntype Store struct{}\n\nfunc (s *Store) Get() {}\n",
        "app/a.go": "package app\n\nimport \"ex.com/d/store\"\n\nfunc Run() {\n\tvar s store.Store\n\ts.Get()\n}\n"}, ["app/a.go::Run>store/s.go::Store.Get"]),
    "go_two_names_one_type": ({**GO,
        "store/s.go": "package store\n\ntype Store struct{}\n\nfunc (s *Store) Get() {}\n",
        "app/a.go": "package app\n\nimport \"ex.com/d/store\"\n\nfunc Copy(src, dst *store.Store) {\n\tdst.Get()\n}\n"}, ["app/a.go::Copy>store/s.go::Store.Get"]),
    # --- branch scopes, locals beside calls, local classes, nested lambdas
    "if_branch_go": ({**GO,
        "a/a.go": "package a\n\ntype A struct{}\n\nfunc (x *A) Go() {}\n",
        "app/app.go": "package app\n\nimport \"ex.com/d/a\"\n\ntype B struct{}\n\nfunc (x *B) Go() {}\n\nfunc Run(cond bool, v *a.A) {\n\tif cond {\n\t\tvar v *B\n\t\tv.Go()\n\t} else {\n\t\tv.Go()\n\t}\n\tv.Go()\n}\n"},
        ["app/app.go::Run>a/a.go::A.Go", "app/app.go::Run>app/app.go::B.Go"]),
    "if_branch_java": ({**JV,
        J + "x/A.java": "package x;\npublic class A { public void f() {} }\n",
        J + "x/B.java": "package x;\npublic class B { public void f() {} }\n",
        J + "y/S.java": "package y;\nimport x.A;\nimport x.B;\npublic class S {\n  private final A item = new A();\n  void go(boolean c) {\n    if (c) {\n      B item = new B();\n      item.f();\n    } else {\n      item.f();\n    }\n    item.f();\n  }\n}\n"},
        ["src/y/S.java::S.go>src/x/A.java::A.f", "src/y/S.java::S.go>src/x/B.java::B.f"]),
    "if_branch_cpp": ({"a.hpp": "class A {\npublic:\n  void go() {}\n};\n",
                       "m.cpp": "#include \"a.hpp\"\nclass B {\npublic:\n  void go() {}\n};\nvoid run(bool c, A x) {\n  if (c) {\n    B x;\n    x.go();\n  } else {\n    x.go();\n  }\n  x.go();\n}\n"},
        ["m.cpp::run>m.cpp::B.go", "m.cpp::run>a.hpp::A.go"]),
    "if_branch_ts": ({**TS,
        "src/a.ts": "export class A { go() {} }\n",
        "src/b.ts": "export class B { go() {} }\n",
        "src/m.ts": "import { A } from './a';\nimport { B } from './b';\nexport function run(c: boolean, x: A) {\n  if (c) {\n    const x: B = new B();\n    x.go();\n  } else {\n    x.go();\n  }\n  x.go();\n}\n"},
        ["src/m.ts::run>src/a.ts::A.go", "src/m.ts::run>src/b.ts::B.go"]),
    "java_local_var_beside_bare_call": ({**JV,
        J + "y/S.java": "package y;\npublic class S {\n  void save() {}\n  void go() {\n    String save = \"x\";\n    save();\n  }\n}\n"},
        ["src/y/S.java::S.go>src/y/S.java::S.save"]),
    "cpp_local_class_no_capture": ({"m.cpp": "class A {\npublic:\n  void go() {}\n};\nvoid run() {\n  A a;\n  class Local {\n  public:\n    void work() { a.go(); }\n  };\n}\n"},
        []),
    "ts_lambda_param_hides_typed_param": ({**TS, **CLIENT_TS,
        "src/load.ts": "import { ApiClient } from './client';\nexport const load = (client: ApiClient, xs: string[]) => xs.map(client => client.get());\n"},
        []),
    "java_lambda_param_hides_typed_param": ({**JV,
        J + "x/ApiClient.java": "package x;\npublic class ApiClient { public void get() {} }\n",
        J + "y/S.java": "package y;\nimport x.ApiClient;\nimport java.util.List;\npublic class S {\n  void go(List<String> xs, ApiClient client) {\n    xs.forEach(o -> xs.forEach(client -> client.get()));\n  }\n}\n"},
        []),
    "kotlin_lambda_param_hides_typed_param": ({**KT,
        J + "x/ApiClient.kt": "package x\n\nclass ApiClient {\n    fun get() {}\n}\n",
        J + "y/S.kt": "package y\n\nimport x.ApiClient\n\nclass S {\n    fun go(xs: List<String>, client: ApiClient) {\n        xs.forEach { o -> xs.forEach { client -> client.get() } }\n    }\n}\n"},
        []),
    "cpp_header_fields_method_in_cpp": ({"inner.hpp": "#pragma once\nclass Inner {\npublic:\n  void plain();\n  void pointed();\n  void referred();\n  void smart();\n};\n",
                                         "widget.hpp": "#pragma once\n#include <memory>\n#include \"inner.hpp\"\nclass Widget {\n  Inner member_;\n  Inner* ptr_;\n  Inner& ref_;\n  std::unique_ptr<Inner> smart_;\npublic:\n  void run();\n};\n",
                                         "widget.cpp": "#include \"widget.hpp\"\nvoid Inner::plain() {}\nvoid Inner::pointed() {}\nvoid Inner::referred() {}\nvoid Inner::smart() {}\nvoid Widget::run() {\n  member_.plain();\n  ptr_->pointed();\n  ref_.referred();\n  smart_->smart();\n}\n"},
        ["widget.cpp::Widget.run>widget.cpp::Inner.plain", "widget.cpp::Widget.run>widget.cpp::Inner.pointed",
         "widget.cpp::Widget.run>widget.cpp::Inner.referred", "widget.cpp::Widget.run>widget.cpp::Inner.smart"]),
    "cpp_two_classes_same_field_name": ({"a.hpp": "#pragma once\nclass Alpha {\npublic:\n  void go();\n};\nclass A {\n  Alpha item_;\npublic:\n  void run();\n};\n",
                                         "b.hpp": "#pragma once\nclass Beta {\npublic:\n  void go();\n};\nclass B {\n  Beta item_;\npublic:\n  void run();\n};\n",
                                         "main.cpp": "#include \"a.hpp\"\n#include \"b.hpp\"\nvoid Alpha::go() {}\nvoid Beta::go() {}\nvoid A::run() { item_.go(); }\nvoid B::run() { item_.go(); }\n"},
        ["main.cpp::A.run>main.cpp::Alpha.go", "main.cpp::B.run>main.cpp::Beta.go"]),
    "cpp_local_typed_receivers": ({"foo.hpp": "class Foo {\npublic:\n  void plain();\n  void bound();\n  void looped();\n};\n",
                                   "m.cpp": "#include \"foo.hpp\"\nvoid Foo::plain() {}\nvoid Foo::bound() {}\nvoid Foo::looped() {}\nvoid construct() {\n  Foo x( 1 );\n  x.plain();\n}\nvoid bind_ref() {\n  const Foo &x = list[0];\n  x.bound();\n}\nvoid range_loop(std::vector<Foo>& xs) {\n  for( Foo &x : xs ) {\n    x.looped();\n  }\n}\nvoid auto_loop(std::vector<Foo>& xs) {\n  for( auto &x : xs ) {\n    x.looped();\n  }\n}\n"},
        ["m.cpp::construct>m.cpp::Foo.plain", "m.cpp::bind_ref>m.cpp::Foo.bound", "m.cpp::range_loop>m.cpp::Foo.looped"]),
    "go_struct_other_file_field_method": ({**GO, **STORE_GO,
        "api/types.go": "package api\n\nimport \"ex.com/d/store\"\n\ntype Server struct {\n\tstore *store.Store\n}\n",
        "api/server.go": "package api\n\nfunc (s *Server) Get() int {\n\treturn s.store.Get(1)\n}\n"},
        ["api/server.go::Server.Get>store/store.go::Store.Get"]),
    "ts_const_hoist_closure": ({**TS,
        "src/a.ts": "export function save() {}\n",
        "src/m.ts": "import { save } from './a';\nexport function go() {\n  const fn = () => save();\n  const save = () => 1;\n  return fn();\n}\n"},
        []),
    "ts_var_loop_hoist": ({**TS,
        "src/a.ts": "export function save() {}\n",
        "src/m.ts": "import { save } from './a';\nexport function go(list: any[]) {\n  for (var save of list) {}\n  save();\n}\n"},
        []),
    "ts_class_hoist_block": ({**TS,
        "src/store.ts": "export class Store { static open() {} }\n",
        "src/m.ts": "import { Store } from './store';\nexport function go() {\n  Store.open();\n  class Store {}\n}\n"},
        []),
    "ts_const_hoist_file_fn": ({**TS,
        "src/m.ts": "function save() {}\nexport function go() {\n  const fn = () => save();\n  const save = () => 1;\n  return fn();\n}\n"},
        []),
    # --- round 3: field order, qualified classes, local function symbols, `X::f()` qualifier
    "cpp_inline_method_field_after": ({
        "translation.h": "class translation {\npublic:\n  const char *translated() const;\n};\n",
        "translation.cpp": '#include "translation.h"\nconst char *translation::translated() const { return ""; }\n',
        "vitamin.hpp": '#include "translation.h"\nclass vitamin {\n  const char *name() const { return name_.translated(); }\n  translation name_;\n};\n'},
        ["vitamin.hpp::vitamin.name>translation.cpp::translation.translated"]),
    "cpp_inline_method_field_private_after": ({
        "translation.h": "class translation {\npublic:\n  const char *translated() const;\n};\n",
        "translation.cpp": '#include "translation.h"\nconst char *translation::translated() const { return ""; }\n',
        "vitamin.hpp": '#include "translation.h"\nclass vitamin {\npublic:\n  const char *name() const { return name_.translated(); }\nprivate:\n  translation name_;\n};\n'},
        ["vitamin.hpp::vitamin.name>translation.cpp::translation.translated"]),
    "cpp_qualified_class_field": ({
        "m.cpp": "struct data_t {\n  bool ok() { return true; }\n};\nclass outer::impl {\n  data_t data;\n  void go();\n};\nvoid outer::impl::go() { data.ok(); }\n"},
        ["m.cpp::impl.go>m.cpp::data_t.ok"]),
    "ts_callback_arrow_local_fn_symbol": ({**TS,
        "a.test.ts": "test('x', () => {\n  const lum = (h: string) => h.length;\n  const on = (h: string) => lum(h);\n  lum('a');\n});\n"},
        ["a.test.ts::on>a.test.ts::lum"]),
    "cpp_colon_qualifier_not_hidden": ({
        "g.hpp": "class grp {\npublic:\n  static bool contains(int g);\n};\n",
        "g.cpp": '#include "g.hpp"\nbool grp::contains(int g) { return true; }\n',
        "u.cpp": '#include "g.hpp"\nvoid run(int grp) { grp::contains(grp); }\n'},
        ["u.cpp::run>g.cpp::grp.contains"]),
    # --- an unbound C/C++ receiver resolves only through `::`
    "cpp_dot_unbound_receiver": ({
        "cfg.h": "class Cfg {\npublic:\n  void load();\n};\n",
        "cfg.cpp": '#include "cfg.h"\nvoid Cfg::load() {}\n',
        "main.cpp": '#include "cfg.h"\nvoid run() { Cfg.load(); }\n'},
        []),
    "cpp_arrow_unbound_receiver": ({
        "cfg.h": "class Cfg {\npublic:\n  void load();\n};\n",
        "cfg.cpp": '#include "cfg.h"\nvoid Cfg::load() {}\n',
        "main.cpp": '#include "cfg.h"\nvoid run() { Cfg->load(); }\n'},
        []),
    "cpp_colon_unbound_receiver": ({
        "cfg.h": "class Cfg {\npublic:\n  void load();\n};\n",
        "cfg.cpp": '#include "cfg.h"\nvoid Cfg::load() {}\n',
        "main.cpp": '#include "cfg.h"\nvoid run() { Cfg::load(); }\n'},
        ["main.cpp::run>cfg.cpp::Cfg.load"]),
    # --- a prototype's or function type's parameter names stay in their own list
    "cpp_prototype_param_vs_field": ({
        "ab.hpp": "class Alpha {\npublic:\n  void go() {}\n};\nclass Beta {\npublic:\n  void go() {}\n};\n",
        "w.hpp": '#include "ab.hpp"\nclass W {\npublic:\n  Alpha item;\n  void set(Beta item);\n  void run() { item.go(); }\n};\n'},
        ["w.hpp::W.run>ab.hpp::Alpha.go"]),
    "cpp_prototype_param_vs_method": ({
        "w.hpp": "class W {\npublic:\n  int size() { return 1; }\n  void f(int size);\n  void g() { size(); }\n};\n"},
        ["w.hpp::W.g>w.hpp::W.size"]),
    "cpp_function_type_param_name": ({
        "ab.hpp": "class Alpha {\npublic:\n  void go() {}\n};\nclass Beta {\npublic:\n  void go() {}\n};\n",
        "m.cpp": '#include "ab.hpp"\nvoid run(Alpha x, void (*cb)(Beta x)) { x.go(); }\n'},
        ["m.cpp::run>ab.hpp::Alpha.go"]),
    # --- `this.x` reads the own class only, a bare name reads the enclosing classes too
    "java_this_field_not_outer": ({**JV,
        J + "x/T.java": "package x;\npublic class T { public void close() {} }\n",
        J + "y/S.java": "package y;\nimport x.T;\npublic class S {\n  private T res;\n  class Inner extends Base {\n    void a() { this.res.close(); }\n  }\n}\n"},
        []),
    "java_anon_this_field_not_outer": ({**JV,
        J + "x/T.java": "package x;\npublic class T { public void close() {} }\n",
        J + "y/S.java": "package y;\nimport x.T;\npublic class S {\n  private T res;\n  Object go() {\n    return new Base() { void a() { this.res.close(); } };\n  }\n}\n"},
        []),
    "java_nested_bare_outer_field": ({**JV,
        J + "x/T.java": "package x;\npublic class T { public void close() {} }\n",
        J + "y/S.java": "package y;\nimport x.T;\npublic class S {\n  private T res;\n  class Inner {\n    void a() { res.close(); }\n  }\n}\n"},
        ["src/y/S.java::Inner.a>src/x/T.java::T.close"]),
    # --- declarations in a `switch` body and a classic `for` header
    "ts_switch_case_const": ({**TS,
        "src/a.ts": "export function save() {}\n",
        "src/m.ts": "import { save } from './a';\nexport function go(k: number, o: any) {\n  switch (k) {\n    case 1:\n      const save = o.save;\n      save();\n  }\n}\n"},
        []),
    "ts_switch_default_const": ({**TS,
        "src/a.ts": "export function save() {}\n",
        "src/m.ts": "import { save } from './a';\nexport function go(k: number, o: any) {\n  switch (k) {\n    default:\n      const save = o.save;\n      save();\n  }\n}\n"},
        []),
    "ts_classic_for_let": ({**TS,
        "src/a.ts": "export function save() {}\n",
        "src/m.ts": "import { save } from './a';\nexport function go(o: any) {\n  for (let save = o.first; save; save = o.next) { save(); }\n}\n"},
        []),
    "ts_classic_for_let_ends_with_loop": ({**TS,
        "src/a.ts": "export function save() {}\n",
        "src/m.ts": "import { save } from './a';\nexport function go(o: any) {\n  for (let save = 0; save < 3; save++) {}\n  save();\n}\n"},
        ["src/m.ts::go>src/a.ts::save"]),
    # --- a `static` C/C++ function is unreachable only through a header's companion source
    "c_static_inline_header_function": ({
        "util.h": "static inline int clamp(int v, int lo, int hi) {\n  return v < lo ? lo : (v > hi ? hi : v);\n}\n",
        "main.c": '#include "util.h"\nint run(void) {\n  return clamp(5, 0, 3);\n}\n'},
        ["main.c::run>util.h::clamp"]),
    "cpp_static_and_inline_header_functions": ({
        "util.hpp": "static inline int clampi(int v) { return v; }\ninline int twice(int v) { return v * 2; }\n",
        "main.cpp": '#include "util.hpp"\nint run() {\n  return clampi(1) + twice(2);\n}\n'},
        ["main.cpp::run>util.hpp::clampi", "main.cpp::run>util.hpp::twice"]),
    "c_direct_include_of_a_source_keeps_its_static_function": ({
        "parser.c": "static int parse_digit(char c) {\n  return c - '0';\n}\nint parse(const char *s) {\n  return parse_digit(s[0]);\n}\n",
        "test_parser.c": '#include "parser.c"\nint test_digit(void) {\n  return parse_digit(\'7\');\n}\n'},
        ["parser.c::parse>parser.c::parse_digit", "test_parser.c::test_digit>parser.c::parse_digit"]),
    "c_static_function_of_a_standalone_header": ({
        "u.h": "static int once(void) {\n  return 1;\n}\n",
        "m.c": '#include "u.h"\nint run(void) {\n  return once();\n}\n'},
        ["m.c::run>u.h::once"]),
    "cpp_static_overload_beside_a_public_one": ({
        "cal.h": "int clipped(int d);\n",
        "cal.cpp": '#include "cal.h"\nstatic int clipped(int n, int t) {\n  return n - t;\n}\nint clipped(int d) {\n  return clipped(d, 1);\n}\n',
        "msg.cpp": '#include "cal.h"\nint show() {\n  return clipped(3);\n}\n'},
        ["msg.cpp::show>cal.cpp::clipped"]),
    # --- Go explicit import alias and literal-typed locals
    "go_import_alias_equals_dir": ({
        **GO,
        "config/config.go": "package cfg\n\nfunc Load() {}\n",
        "api/api.go": 'package api\n\nimport config "ex.com/d/config"\n\nfunc Run() {\n\tconfig.Load()\n}\n'},
        ["api/api.go::Run>config/config.go::Load"]),
    "go_import_unaliased_declared_package": ({
        **GO,
        "config/config.go": "package cfg\n\nfunc Load() {}\n",
        "api/api.go": 'package api\n\nimport "ex.com/d/config"\n\nfunc Run() {\n\tcfg.Load()\n}\n'},
        ["api/api.go::Run>config/config.go::Load"]),
    "go_short_var_struct_literal": ({
        **GO, **STORE_GO,
        "api/api.go": 'package api\n\nimport "ex.com/d/store"\n\nfunc Run() {\n\ts := store.Store{}\n\ts.Get(1)\n}\n'},
        ["api/api.go::Run>store/store.go::Store.Get"]),
    "go_short_var_addr_struct_literal": ({
        **GO, **STORE_GO,
        "api/api.go": 'package api\n\nimport "ex.com/d/store"\n\nfunc Run() {\n\ts := &store.Store{}\n\ts.Get(1)\n}\n'},
        ["api/api.go::Run>store/store.go::Store.Get"]),
    "go_short_var_slice_literal": ({
        **GO, **STORE_GO,
        "api/api.go": 'package api\n\nimport "ex.com/d/store"\n\nfunc Run() {\n\ts := []store.Store{}\n\ts.Get(1)\n}\n'},
        []),
    "go_short_var_same_package_literal": ({
        **GO, **STORE_GO,
        "store/run.go": "package store\n\ntype Local struct{}\n\nfunc (s *Local) Get() {}\n\nfunc Run() {\n\ts := Local{}\n\ts.Get(1)\n}\n"},
        ["store/run.go::Run>store/run.go::Local.Get"]),
    "go_short_var_positional_literals": ({
        **GO,
        "store/store.go": "package store\n\ntype Store struct{}\n\nfunc (s *Store) Get() {}\n\ntype Cache struct{}\n\nfunc (c *Cache) Get() {}\n",
        "api/api.go": 'package api\n\nimport "ex.com/d/store"\n\nfunc Run() {\n\ta, b := store.Cache{}, store.Store{}\n\ta.Get()\n\tb.Get()\n}\n'},
        ["api/api.go::Run>store/store.go::Cache.Get", "api/api.go::Run>store/store.go::Store.Get"]),
    "go_short_var_mismatched_counts": ({
        **GO,
        "store/store.go": "package store\n\ntype Store struct{}\n\nfunc (s *Store) Get() {}\n\nfunc Pair() (Store, int) { return Store{}, 0 }\n",
        "api/api.go": 'package api\n\nimport "ex.com/d/store"\n\nfunc Run() {\n\ta, b := store.Pair()\n\ta.Get()\n}\n'},
        ["api/api.go::Run>store/store.go::Pair"]),
    # --- Rust struct-literal (no written type) local
    "rust_let_struct_literal": ({
        **CARGO,
        "src/lib.rs": "struct A;\nstruct B;\n\nimpl A {\n    fn go(&self) {}\n}\n\nimpl B {\n    fn go(&self) {}\n}\n\npub fn run() {\n    let x = A {};\n    x.go();\n}\n"},
        ["src/lib.rs::run>src/lib.rs::A.go"]),
    # --- one field step for `a.b.m()`, no guessing for longer chains
    "go_field_chain_one_step": ({
        **GO,
        "store/store.go": (
            "package store\n\n"
            "type C struct{}\n\nfunc (c *C) M() {}\n\n"
            "type Z struct{}\n\nfunc (z *Z) M() {}\n\n"
            "type B struct {\n\tc *C\n}\n\nfunc (b *B) M() {}\n\n"
            "type A struct {\n\tb *B\n}\n"
        ),
        "store/run.go": (
            "package store\n\n"
            "func Go(a *A) {\n\ta.b.M()\n}\n\n"
            "func Unknown(x interface{}) {\n\tx.b.M()\n}\n\n"
            "func Unbound() {\n\tx.b.M()\n}\n\n"
            "func Deep(a *A) {\n\ta.b.c.M()\n}\n"
        ),
    }, ["store/run.go::Go>store/store.go::B.M"]),
    "java_field_chain_one_step": ({
        **JV,
        J + "x/C.java": "package x;\npublic class C { public void m() {} }\n",
        J + "x/Z.java": "package x;\npublic class Z { public void m() {} }\n",
        J + "x/B.java": "package x;\npublic class B { public C c; public void m() {} }\n",
        J + "x/A.java": "package x;\npublic class A { public B b; }\n",
        J + "y/S.java": (
            "package y;\nimport x.A;\nimport x.B;\nimport x.C;\nimport x.Z;\n"
            "public class S {\n"
            "  void go(A a) { a.b.m(); }\n"
            "  void unknown(Object x) { x.b.m(); }\n"
            "  void unbound() { x.b.m(); }\n"
            "  void deep(A a) { a.b.c.m(); }\n"
            "}\n"
        ),
    }, ["src/y/S.java::S.go>src/x/B.java::B.m"]),
    "java_field_chain_external_root_no_guess": ({
        **JV,
        J + "x/client.java": "package x;\npublic class client { public void send() {} }\n",
        J + "y/T.java": (
            "package y;\nimport x.client;\n"
            "public class T {\n"
            "  void go(External other) { other.client.send(); }\n"
            "}\n"
        ),
    }, []),
    "kotlin_field_chain_one_step": ({
        **KT,
        J + "x/C.kt": "package x\n\nclass C {\n    fun m() {}\n}\n",
        J + "x/Z.kt": "package x\n\nclass Z {\n    fun m() {}\n}\n",
        J + "x/B.kt": "package x\n\nclass B {\n    val c: C = C()\n    fun m() {}\n}\n",
        J + "x/A.kt": "package x\n\nclass A {\n    val b: B = B()\n}\n",
        J + "y/S.kt": (
            "package y\n\nimport x.A\nimport x.B\nimport x.C\n\n"
            "class S {\n"
            "    fun go(a: A) {\n        a.b.m()\n    }\n"
            "    fun unknown(x: Any) {\n        x.b.m()\n    }\n"
            "    fun unbound() {\n        x.b.m()\n    }\n"
            "    fun deep(a: A) {\n        a.b.c.m()\n    }\n"
            "}\n"
        ),
    }, ["src/y/S.kt::S.go>src/x/B.kt::B.m"]),
    "ts_field_chain_one_step": ({
        **TS,
        "src/b.ts": (
            "export class C {\n  m() {}\n}\n"
            "export class Z {\n  m() {}\n}\n"
            "export class B {\n  c: C;\n  m() {}\n}\n"
        ),
        "src/a.ts": (
            "import { B } from './b';\n"
            "export class A {\n  b: B;\n}\n"
        ),
        "src/load.ts": (
            "import { A } from './a';\n"
            "export function go(a: A) {\n  a.b.m();\n}\n"
            "export function unknown(x: any) {\n  x.b.m();\n}\n"
            "export function unbound() {\n  x.b.m();\n}\n"
            "export function deep(a: A) {\n  a.b.c.m();\n}\n"
        ),
    }, ["src/load.ts::go>src/b.ts::B.m"]),
    "cpp_field_chain_one_step": ({
        "ab.hpp": (
            "class C {\npublic:\n  void m() {}\n};\n"
            "class Z {\npublic:\n  void m() {}\n};\n"
            "class B {\npublic:\n  C c;\n  void m() {}\n};\n"
            "class A {\npublic:\n  B b;\n};\n"
        ),
        "m.cpp": (
            '#include "ab.hpp"\n'
            "void go(A a) {\n  a.b.m();\n}\n"
            "void unknown(Unknown& x) {\n  x.b.m();\n}\n"
            "void unbound() {\n  x.b.m();\n}\n"
            "void deep(A a) {\n  a.b.c.m();\n}\n"
        ),
    }, ["m.cpp::go>ab.hpp::B.m"]),
    # --- Kotlin: a same-package function in another file answers only a receiver-free caller
    "kt_same_package_expression_body_caller": ({**KT,
        J + "a/A.kt": "package a\n\nfun helper(): Int = 1\n",
        J + "a/B.kt": "package a\n\nfun use(): Int = helper()\n"},
        ["src/a/B.kt::use>src/a/A.kt::helper"]),
    "kt_same_package_stops_before_star_import": ({**KT,
        J + "a/A.kt": "package a\n\nfun helper(): Int = 1\n",
        J + "b/X.kt": "package b\n\nfun helper(): Int = 2\n",
        J + "a/B.kt": "package a\n\nimport b.*\n\nclass C { fun use(): Int = helper() }\n"},
        []),
    "kt_inherited_member_vs_same_package_fun": ({**KT,
        J + "a/Base.kt": "package a\n\nopen class Base {\n    open fun run() {}\n}\n",
        J + "a/Sub.kt": "package a\n\nclass Sub : Base() {\n    fun go() { run() }\n}\n",
        J + "a/Top.kt": "package a\n\nfun run() {}\n"},
        []),
    # --- Kotlin: only a receiver-free top-level call reaches another file's same-package function
    "kt_package_fun_top_level_caller": ({**KT,
        J + "a/A.kt": "package a\n\nfun other(): Int = 1\n",
        J + "a/B.kt": "package a\n\nfun use(): Int {\n    return other()\n}\n"},
        ["src/a/B.kt::use>src/a/A.kt::other"]),
    "kt_package_fun_in_class_method": ({**KT,
        J + "a/A.kt": "package a\n\nfun other(): Int = 1\n",
        J + "a/B.kt": "package a\n\nclass B {\n    fun use(): Int = other()\n}\n"},
        []),
    "kt_package_fun_in_extension_function": ({**KT,
        J + "a/A.kt": "package a\n\nfun other(): Int = 1\n",
        J + "a/B.kt": "package a\n\nfun String.use(): Int = other()\n"},
        []),
    "kt_package_fun_in_with_lambda": ({**KT,
        J + "a/A.kt": "package a\n\nfun other(): Int = 1\n",
        J + "a/B.kt": "package a\n\nfun use(x: Int) {\n    with(x) { other() }\n}\n"},
        []),
    "kt_package_fun_in_anonymous_object": ({**KT,
        J + "a/A.kt": "package a\n\nfun other(): Int = 1\n",
        J + "a/B.kt": "package a\n\nfun use() {\n    val o = object : T {\n        fun g() { other() }\n    }\n}\n"},
        []),
    "kt_package_fun_two_visible_definitions": ({**KT,
        J + "a/A.kt": "package a\n\nfun other(): Int = 1\n",
        J + "a/C.kt": "package a\n\nfun other(): Int = 2\n",
        J + "a/B.kt": "package a\n\nfun use(): Int {\n    return other()\n}\n"},
        []),
    "kt_package_fun_private_in_other_file": ({**KT,
        J + "a/A.kt": "package a\n\nprivate fun other(): Int = 1\n",
        J + "a/B.kt": "package a\n\nfun use(): Int {\n    return other()\n}\n"},
        []),
    "kt_package_fun_private_does_not_make_two": ({**KT,
        J + "a/A.kt": "package a\n\nprivate fun other(): Int = 1\n",
        J + "a/C.kt": "package a\n\nfun other(): Int = 2\n",
        J + "a/B.kt": "package a\n\nfun use(): Int {\n    return other()\n}\n"},
        ["src/a/B.kt::use>src/a/C.kt::other"]),
    # --- Java/Kotlin dotted types and qualifiers match only the full class name
    "java_dotted_package_qualifier_full_name": ({**JV,
        J + "x/Foo.java": "package x;\npublic class Foo { public static void create() {} }\n",
        J + "z/Foo.java": "package z;\npublic class Foo { public static void create() {} }\n",
        J + "y/Svc.java": "package y;\nimport x.Foo;\npublic class Svc {\n  void go() { z.Foo.create(); }\n}\n"},
        ["src/y/Svc.java::Svc.go>src/z/Foo.java::Foo.create"]),
    "java_external_qualified_type_never_matches_last_segment": ({**JV,
        J + "x/Files.java": "package x;\npublic class Files { public static void delete() {} }\n",
        J + "y/Svc.java": "package y;\nimport x.Files;\npublic class Svc {\n  void go() { java.nio.file.Files.delete(); }\n}\n"},
        []),
    "java_nested_type_same_package": ({**JV,
        J + "a/O.java": "package a;\npublic class O {\n  public static class B {\n    public static void mk() {}\n  }\n}\n",
        J + "a/Use.java": "package a;\npublic class Use {\n  void go() { O.B.mk(); }\n}\n"},
        ["src/a/Use.java::Use.go>src/a/O.java::B.mk"]),
    "java_qualified_parameter_type_full_name": ({**JV,
        J + "x/Foo.java": "package x;\npublic class Foo { public void work() {} }\n",
        J + "z/Foo.java": "package z;\npublic class Foo { public void work() {} }\n",
        J + "y/Svc.java": "package y;\nimport x.Foo;\npublic class Svc {\n  void good(z.Foo x) { x.work(); }\n  void bad(java.util.Foo x) { x.work(); }\n}\n"},
        ["src/y/Svc.java::Svc.good>src/z/Foo.java::Foo.work"]),
    "kt_dotted_package_qualifier_full_name": ({**KT,
        J + "x/Foo.kt": "package x\n\nclass Foo {\n    companion object {\n        fun create() {}\n    }\n}\n",
        J + "z/Foo.kt": "package z\n\nclass Foo {\n    companion object {\n        fun create() {}\n    }\n}\n",
        J + "y/Svc.kt": "package y\n\nimport x.Foo\n\nclass Svc {\n    fun go() { z.Foo.create() }\n}\n"},
        ["src/y/Svc.kt::Svc.go>src/z/Foo.kt::Foo.create"]),
    "kt_dotted_parameter_type_full_name": ({**KT,
        J + "x/Foo.kt": "package x\n\nclass Foo {\n    fun work() {}\n}\n",
        J + "z/Foo.kt": "package z\n\nclass Foo {\n    fun work() {}\n}\n",
        J + "y/Svc.kt": "package y\n\nimport x.Foo\n\nclass Svc {\n    fun good(x: z.Foo) { x.work() }\n    fun bad(x: java.util.Foo) { x.work() }\n}\n"},
        ["src/y/Svc.kt::Svc.good>src/z/Foo.kt::Foo.work"]),
    "kt_nested_type_same_package": ({**KT,
        J + "a/O.kt": "package a\n\nclass O {\n    object B {\n        fun mk() {}\n    }\n}\n",
        J + "a/Use.kt": "package a\n\nfun go() { O.B.mk() }\n"},
        ["src/a/Use.kt::go>src/a/O.kt::B.mk"]),
    # --- TS: `ns.Type` resolves only when `ns` is an import binding
    "ts_ns_type_resolves_only_through_import_binding": ({**TS,
        "src/types.ts": "export class Type {\n  work() {}\n  static create() {}\n}\n",
        "src/use.ts": (
            "import * as ns from './types';\n"
            "export function good(x: ns.Type) { x.work(); }\n"
            "export function bad(y: other.Type) { y.work(); }\n"
            "export function qualifierGood() { ns.Type.create(); }\n"
            "export function qualifierBad() { other.Type.create(); }\n"
        )},
        ["src/use.ts::good>src/types.ts::Type.work",
         "src/use.ts::qualifierGood>src/types.ts::Type.create"]),
    # --- JVM simple-type precedence: explicit import, own file, same package, star import
    "java_star_import_nested_type_same_package": ({**JV,
        J + "a/Outer.java": "package a;\npublic class Outer {\n  public static class Config { public void load() {} }\n}\n",
        J + "a/Use.java": "package a;\nimport ext.*;\npublic class Use {\n  void go() {\n    Config c = null;\n    c.load();\n  }\n}\n"},
        []),
    "java_star_import_top_level_type_same_package": ({**JV,
        J + "a/Outer.java": "package a;\npublic class Outer {\n  public static class Config { public void load() {} }\n}\n",
        J + "a/Config.java": "package a;\npublic class Config { public void load() {} }\n",
        J + "a/Use.java": "package a;\nimport ext.*;\npublic class Use {\n  void go() {\n    Config c = null;\n    c.load();\n  }\n}\n"},
        ["src/a/Use.java::Use.go>src/a/Config.java::Config.load"]),
    "java_same_package_type_beats_star_import": ({**JV,
        J + "a/Config.java": "package a;\npublic class Config { public void load() {} }\n",
        J + "b/Config.java": "package b;\npublic class Config { public void load() {} }\n",
        J + "a/Use.java": "package a;\nimport b.*;\npublic class Use {\n  void go() {\n    Config c = null;\n    c.load();\n  }\n}\n"},
        ["src/a/Use.java::Use.go>src/a/Config.java::Config.load"]),
    "kt_star_import_nested_type_same_package": ({**KT,
        J + "a/Outer.kt": "package a\n\nclass Outer {\n    class Config {\n        fun load() {}\n    }\n}\n",
        J + "a/Use.kt": "package a\n\nimport ext.*\n\nclass Use {\n    fun go(c: Config) {\n        c.load()\n    }\n}\n"},
        []),
    "kt_star_import_top_level_type_same_package": ({**KT,
        J + "a/Outer.kt": "package a\n\nclass Outer {\n    class Config {\n        fun load() {}\n    }\n}\n",
        J + "a/Config.kt": "package a\n\nclass Config {\n    fun load() {}\n}\n",
        J + "a/Use.kt": "package a\n\nimport ext.*\n\nclass Use {\n    fun go(c: Config) {\n        c.load()\n    }\n}\n"},
        ["src/a/Use.kt::Use.go>src/a/Config.kt::Config.load"]),
    "kt_same_package_type_beats_star_import": ({**KT,
        J + "a/Config.kt": "package a\n\nclass Config {\n    fun load() {}\n}\n",
        J + "b/Config.kt": "package b\n\nclass Config {\n    fun load() {}\n}\n",
        J + "a/Use.kt": "package a\n\nimport b.*\n\nclass Use {\n    fun go(c: Config) {\n        c.load()\n    }\n}\n"},
        ["src/a/Use.kt::Use.go>src/a/Config.kt::Config.load"]),
    # --- a C/C++ `::` qualifier names a type, never a local or file variable of that name
    "cpp_colon_qualifier_local_of_same_name": ({
        "box.hpp": "namespace ns {\nclass Box {\npublic:\n  static void make();\n};\n}\nclass Other {\npublic:\n  static void make();\n};\n",
        "box.cpp": '#include "box.hpp"\nvoid ns::Box::make() {}\nvoid Other::make() {}\n',
        "main.cpp": '#include "box.hpp"\nvoid run() {\n  Other Box;\n  ns::Box::make();\n}\n'},
        ["main.cpp::run>box.cpp::Box.make"]),
    # --- a name bound to an external target and a repo target names neither: no edge
    "ts_external_import_beside_repo_import": ({**TS,
        "src/a.ts": "export function load() {}\n",
        "src/m.ts": "import { load } from 'ext';\nimport { load } from './a';\nexport function run() { load(); }\n"},
        []),
    "ts_repo_import_only": ({**TS,
        "src/a.ts": "export function load() {}\n",
        "src/m.ts": "import { load } from './a';\nexport function run() { load(); }\n"},
        ["src/m.ts::run>src/a.ts::load"]),
    "java_external_import_beside_repo_import": ({**JV,
        J + "x/Repo.java": "package x;\npublic class Repo { public void save() {} }\n",
        J + "y/S.java": "package y;\nimport x.Repo;\nimport ext.Repo;\npublic class S {\n  void go(Repo r) { r.save(); }\n}\n"},
        []),
    "java_repo_import_only": ({**JV,
        J + "x/Repo.java": "package x;\npublic class Repo { public void save() {} }\n",
        J + "y/S.java": "package y;\nimport x.Repo;\npublic class S {\n  void go(Repo r) { r.save(); }\n}\n"},
        ["src/y/S.java::S.go>src/x/Repo.java::Repo.save"]),
    "rust_external_use_beside_repo_use": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub mod b;\n",
        "src/a.rs": "pub fn work() {}\n",
        "src/b.rs": '#[cfg(feature = "ext")]\nuse ext::work;\n#[cfg(not(feature = "ext"))]\nuse crate::a::work;\npub fn run() { work(); }\n'},
        []),
    "rust_repo_use_only": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub mod b;\n",
        "src/a.rs": "pub fn work() {}\n",
        "src/b.rs": "use crate::a::work;\npub fn run() { work(); }\n"},
        ["src/b.rs::run>src/a.rs::work"]),
    "rust_external_module_beside_repo_module": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub mod b;\n",
        "src/a.rs": "pub fn work() {}\n",
        "src/b.rs": '#[cfg(feature = "ext")]\nuse ext::m;\n#[cfg(not(feature = "ext"))]\nuse crate::a as m;\npub fn run() { m::work(); }\n'},
        []),
    "rust_repo_module_only": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub mod b;\n",
        "src/a.rs": "pub fn work() {}\n",
        "src/b.rs": "use crate::a as m;\npub fn run() { m::work(); }\n"},
        ["src/b.rs::run>src/a.rs::work"]),
    # --- a default import and `require('./m').foo` bind the target's own definition
    "ts_default_fn_other_local_name": ({**TS,
        "src/server.ts": "export default function createServer() { return 1; }\n",
        "src/app.ts": "import make from './server';\nexport function run() { make(); }\n"},
        ["src/app.ts::run>src/server.ts::createServer"]),
    "ts_default_class_static_other_local_name": ({**TS,
        "src/store.ts": "export default class Store {\n  static open() { return 1; }\n}\n",
        "src/app.ts": "import Repo from './store';\nexport function run() { Repo.open(); }\n"},
        ["src/app.ts::run>src/store.ts::Store.open"]),
    "ts_default_object_not_local_name": ({**TS,
        "src/server.ts": "export function make() { return 1; }\nexport default { make };\n",
        "src/app.ts": "import make from './server';\nexport function run() { make(); }\n"},
        []),
    "js_require_member_assigned": ({**TS,
        "lib/x.js": "function foo() { return 1; }\nmodule.exports = { foo };\n",
        "lib/y.js": "const foo = require('./x').foo;\nfunction run() { foo(); }\n"},
        ["lib/y.js::run>lib/x.js::foo"]),
    "js_require_member_direct_call": ({**TS,
        "lib/x.js": "function foo() { return 1; }\nmodule.exports = { foo };\n",
        "lib/y.js": "function run() { require('./x').foo(); }\n"},
        ["lib/y.js::run>lib/x.js::foo"]),
    "js_require_member_external_beside_repo": ({**TS,
        "lib/x.js": "function foo() { return 1; }\nmodule.exports = { foo };\n",
        "lib/y.js": "function foo() { return 2; }\nfunction run() { require('ext').foo(); }\n"},
        []),
    # --- Rust: `use` through another `use`, and an own `fn` beside a `use` of its name
    "rust_use_chain_module_leaf_first": ({**CARGO,
        "src/lib.rs": "pub mod models;\npub mod svc;\n",
        "src/models.rs": "pub struct User;\nimpl User {\n    pub fn new() -> User { User }\n}\n",
        "src/svc.rs": "use crate::models;\nuse models::User;\npub fn run() { let u = User::new(); }\n"},
        ["src/svc.rs::run>src/models.rs::User.new"]),
    "rust_use_chain_module_leaf_second": ({**CARGO,
        "src/lib.rs": "pub mod models;\npub mod svc;\n",
        "src/models.rs": "pub struct User;\nimpl User {\n    pub fn new() -> User { User }\n}\n",
        "src/svc.rs": "use models::User;\nuse crate::models;\npub fn run() { let u = User::new(); }\n"},
        ["src/svc.rs::run>src/models.rs::User.new"]),
    "rust_use_chain_module_alias": ({**CARGO,
        "src/lib.rs": "pub mod models;\npub mod svc;\n",
        "src/models.rs": "pub struct User;\nimpl User {\n    pub fn new() -> User { User }\n}\n",
        "src/svc.rs": "use crate::models as m;\nuse m::User;\npub fn run() { let u = User::new(); }\n"},
        ["src/svc.rs::run>src/models.rs::User.new"]),
    "rust_use_chain_cfg_alias_between_no_edge": ({**CARGO,
        "src/lib.rs": "pub mod plat;\npub mod svc;\n",
        "src/plat.rs": "pub mod unix;\npub mod windows;\n",
        "src/plat/unix.rs": "pub struct Handle;\nimpl Handle {\n    pub fn open() {}\n}\n",
        "src/plat/windows.rs": "pub struct Handle;\nimpl Handle {\n    pub fn open() {}\n}\n",
        "src/svc.rs": "use crate::plat as p;\n#[cfg(unix)]\nuse p::unix as imp;\nuse imp::Handle;\n#[cfg(windows)]\nuse p::windows as imp;\npub fn run() { Handle::open(); }\n"},
        []),
    "rust_use_chain_cfg_alias_between_reversed_no_edge": ({**CARGO,
        "src/lib.rs": "pub mod plat;\npub mod svc;\n",
        "src/plat.rs": "pub mod unix;\npub mod windows;\n",
        "src/plat/unix.rs": "pub struct Handle;\nimpl Handle {\n    pub fn open() {}\n}\n",
        "src/plat/windows.rs": "pub struct Handle;\nimpl Handle {\n    pub fn open() {}\n}\n",
        "src/svc.rs": "use crate::plat as p;\n#[cfg(windows)]\nuse p::windows as imp;\nuse imp::Handle;\n#[cfg(unix)]\nuse p::unix as imp;\npub fn run() { Handle::open(); }\n"},
        []),
    "ts_default_class_field_step": ({**TS, **CLIENT_TS,
        "src/box.ts": "import { ApiClient } from './client';\nexport default class Box {\n  client: ApiClient;\n}\n",
        "src/m.ts": "import B from './box';\nexport function go(b: B) { b.client.get('1'); }\n"},
        ["src/m.ts::go>src/client.ts::ApiClient.get"]),
    "rust_use_cycle_terminates_without_edge": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub mod b;\npub mod svc;\n",
        "src/a.rs": "pub fn b() {}\n",
        "src/b.rs": "pub fn a() {}\n",
        "src/svc.rs": "use a::b;\nuse b::a;\npub fn run() { a(); b(); }\n"},
        []),
    "rust_use_chain_through_external_name": ({**CARGO,
        "src/lib.rs": "pub mod models;\npub mod svc;\n",
        "src/models.rs": "pub struct User;\nimpl User {\n    pub fn new() -> User { User }\n}\n",
        "src/svc.rs": "use ext::models;\nuse models::User;\npub fn run() { let u = User::new(); }\n"},
        []),
    "rust_own_fn_beside_use_at_root": ({**CARGO,
        "src/lib.rs": "pub mod models;\npub mod svc;\n",
        "src/models.rs": "pub fn work() {}\n",
        "src/svc.rs": "use crate::models::work;\nfn work() {}\npub fn run() { work(); }\n"},
        ["src/svc.rs::run>src/svc.rs::work"]),
    "rust_own_fn_beside_use_in_inline_mod": ({**CARGO,
        "src/lib.rs": "pub mod models;\npub mod svc;\n",
        "src/models.rs": "pub fn work() {}\n",
        "src/svc.rs": "mod inner {\n    use crate::models::work;\n    fn work() {}\n    pub fn run() { work(); }\n}\n"},
        ["src/svc.rs::run>src/svc.rs::work"]),
    "rust_own_fn_cfg_on_fn": ({**CARGO,
        "src/lib.rs": "pub mod models;\npub mod svc;\n",
        "src/models.rs": "pub fn work() {}\n",
        "src/svc.rs": 'use crate::models::work;\n#[cfg(feature = "a")]\nfn work() {}\npub fn run() { work(); }\n'},
        []),
    "rust_own_fn_cfg_on_use": ({**CARGO,
        "src/lib.rs": "pub mod models;\npub mod svc;\n",
        "src/models.rs": "pub fn work() {}\n",
        "src/svc.rs": '#[cfg(feature = "a")]\nuse crate::models::work;\nfn work() {}\npub fn run() { work(); }\n'},
        []),
    "rust_block_use_shadows_own_fn": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub mod svc;\n",
        "src/a.rs": "pub fn other() {}\n",
        "src/svc.rs": "fn work() {}\npub fn run() {\n    use crate::a::other as work;\n    work();\n}\n"},
        ["src/svc.rs::run>src/a.rs::other"]),
    # --- Rust: a module-qualified type keeps its path, a chain starts at a child module
    "rust_mod_qualified_param": ({**CARGO,
        "src/lib.rs": "pub mod config;\npub mod svc;\n",
        "src/config.rs": "pub struct Config;\nimpl Config { pub fn validate(&self) {} }\n",
        "src/svc.rs": "use crate::config;\npub fn run(c: &config::Config) { c.validate(); }\n"},
        ["src/svc.rs::run>src/config.rs::Config.validate"]),
    "rust_mod_decl_qualified_param": ({**CARGO,
        "src/main.rs": "mod config;\nfn run(c: config::Config) { c.validate(); }\nfn main() {}\n",
        "src/config.rs": "pub struct Config;\nimpl Config { pub fn validate(&self) {} }\n"},
        ["src/main.rs::run>src/config.rs::Config.validate"]),
    "rust_mod_qualified_field": ({**CARGO,
        "src/lib.rs": "pub mod config;\npub mod svc;\n",
        "src/config.rs": "pub struct Config;\nimpl Config { pub fn validate(&self) {} }\n",
        "src/svc.rs": "use crate::config;\npub struct Svc { cfg: config::Config }\nimpl Svc { pub fn run(&self) { self.cfg.validate(); } }\n"},
        ["src/svc.rs::Svc.run>src/config.rs::Config.validate"]),
    "rust_crate_path_param": ({**CARGO,
        "src/lib.rs": "pub mod config;\npub mod svc;\n",
        "src/config.rs": "pub struct Config;\nimpl Config { pub fn validate(&self) {} }\n",
        "src/svc.rs": "pub fn run(c: &crate::config::Config) { c.validate(); }\n"},
        ["src/svc.rs::run>src/config.rs::Config.validate"]),
    "rust_mod_alias_enum_glob": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub mod b;\n",
        "src/a.rs": "pub struct A;\nimpl A { pub fn go(&self) {} }\npub fn mk() {}\n",
        "src/b.rs": "use super::a::{self, mk};\npub fn run(x: &a::A) { mk(); a::mk(); x.go(); }\n"},
        ["src/b.rs::run>src/a.rs::mk", "src/b.rs::run>src/a.rs::A.go"]),
    "rust_extern_crate_path": ({**CARGO,
        "src/lib.rs": "pub mod config;\npub mod settings;\n",
        "src/config.rs": "pub struct Config;\nimpl Config { pub fn builder() -> Config { Config } }\n",
        "src/settings.rs": "pub fn load() { let s = config::Config::builder(); }\n"},
        []),
    "rust_extern_crate_path_mod": ({**CARGO,
        "src/lib.rs": "pub mod log;\npub mod svc;\n",
        "src/log.rs": "pub mod fmt;\n",
        "src/log/fmt.rs": "pub fn init() {}\n",
        "src/svc.rs": "pub fn load() { log::fmt::init(); }\n"},
        []),
    "rust_external_type_path_same_name": ({**CARGO,
        "src/lib.rs": "pub mod client;\npub mod svc;\n",
        "src/client.rs": "pub struct Client;\nimpl Client { pub fn get(&self) {} }\n",
        "src/svc.rs": "use crate::client::Client;\npub fn load(c: &reqwest::Client) { c.get(); }\n"},
        []),
    "rust_mod_child_call_without_use": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub fn run() { a::f(); }\n",
        "src/a.rs": "pub fn f() {}\n"},
        ["src/lib.rs::run>src/a.rs::f"]),
    # --- Rust: an impl in another imported file, one field step, enum variant literals
    "rust_trait_impl_other_file": ({**CARGO,
        "src/lib.rs": "pub mod store;\npub mod query;\npub mod svc;\n",
        "src/store.rs": "pub struct Store;\n",
        "src/query.rs": "use crate::store::Store;\nimpl Store { pub fn find(&self) {} }\npub struct Q;\n",
        "src/svc.rs": "use crate::store::Store;\nuse crate::query::Q;\npub fn go(s: &Store, q: Q) { s.find(); }\n"},
        ["src/svc.rs::go>src/query.rs::Store.find"]),
    "rust_trait_impl_two_files_no_edge": ({**CARGO,
        "src/lib.rs": "pub mod store;\npub mod a;\npub mod b;\npub mod svc;\n",
        "src/store.rs": "pub struct Store;\n",
        "src/a.rs": "use crate::store::Store;\nimpl Store { pub fn find(&self) {} }\npub struct X;\n",
        "src/b.rs": "use crate::store::Store;\nimpl Store { pub fn find(&self) {} }\npub struct Y;\n",
        "src/svc.rs": "use crate::store::Store;\nuse crate::a::X;\nuse crate::b::Y;\npub fn go(s: &Store) { s.find(); }\n"},
        []),
    "rust_one_field_step": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub mod svc;\n",
        "src/a.rs": "pub struct A { pub b: B }\npub struct B;\nimpl B { pub fn m(&self) {} }\n",
        "src/svc.rs": "use crate::a::A;\npub fn run(a: &A) { a.b.m(); }\n"},
        ["src/svc.rs::run>src/a.rs::B.m"]),
    "rust_two_field_steps_no_edge": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub mod svc;\n",
        "src/a.rs": "pub struct A { pub b: B }\npub struct B { pub c: C }\npub struct C;\nimpl C { pub fn m(&self) {} }\n",
        "src/svc.rs": "use crate::a::A;\npub fn run(a: &A) { a.b.c.m(); }\n"},
        []),
    "rust_field_named_like_local_no_edge": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub mod svc;\n",
        "src/a.rs": "pub struct A { pub b: u32 }\npub struct B;\nimpl B { pub fn m(&self) {} }\n",
        "src/svc.rs": "use crate::a::{A, B};\npub fn run(a: &A, b: &B) { a.b.m(); }\n"},
        []),
    "rust_field_type_from_declaring_file": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub mod real;\npub mod fake;\npub mod svc;\n",
        "src/a.rs": "use crate::real::B;\npub struct A { pub b: B }\n",
        "src/real.rs": "pub struct B;\nimpl B { pub fn m(&self) {} }\n",
        "src/fake.rs": "pub struct B;\nimpl B { pub fn m(&self) {} }\n",
        "src/svc.rs": "use crate::a::A;\nuse crate::fake::B;\npub fn run(a: &A) { a.b.m(); }\n"},
        ["src/svc.rs::run>src/real.rs::B.m"]),
    "rust_enum_struct_pattern": ({**CARGO,
        "src/lib.rs": "pub mod e;\npub mod svc;\n",
        "src/e.rs": "pub enum Msg { Move { x: i32 } }\nimpl Msg { pub fn apply(&self) {} }\n",
        "src/svc.rs": "use crate::e::Msg;\npub fn run() { let v = Msg::Move { x: 1 }; v.apply(); }\n"},
        ["src/svc.rs::run>src/e.rs::Msg.apply"]),
    "rust_variant_named_like_struct_no_edge": ({**CARGO,
        "src/lib.rs": "pub mod e;\npub mod m;\npub mod svc;\n",
        "src/e.rs": "pub enum Msg { Move { x: i32 } }\nimpl Msg { pub fn apply(&self) {} }\n",
        "src/m.rs": "pub struct Move;\nimpl Move { pub fn apply(&self) {} }\n",
        "src/svc.rs": "use crate::e::Msg;\nuse crate::m::Move;\npub fn one() { let v = Msg::Move { x: 1 }; v.apply(); }\npub fn two() { let v = other_crate::Msg::Move { x: 1 }; v.apply(); }\n"},
        ["src/svc.rs::one>src/e.rs::Msg.apply"]),
    "rust_impl_on_same_named_other_type_no_edge": ({**CARGO,
        "src/lib.rs": "pub mod store;\npub mod other;\npub mod svc;\n",
        "src/store.rs": "pub struct Store;\n",
        "src/other.rs": "pub struct Store;\nimpl Store { pub fn find(&self) {} }\npub struct Q;\n",
        "src/svc.rs": "use crate::store::Store;\nuse crate::other::Q;\npub fn go(s: &Store, q: Q) { s.find(); }\n"},
        []),
    "rust_slice_array_tuple_are_not_their_element": ({**CARGO,
        "src/lib.rs": "pub mod item;\npub mod svc;\n",
        "src/item.rs": "pub struct Item;\nimpl Item { pub fn len(&self) -> usize { 0 } }\n",
        "src/svc.rs": "use crate::item::Item;\npub struct S<'a> { items: &'a [Item] }\nimpl<'a> S<'a> { pub fn own(&self) { self.items.len(); } }\npub fn slice(xs: &[Item]) { xs.len(); }\npub fn array(xs: [Item; 3]) { xs.len(); }\npub fn muts<'a>(xs: &'a mut [Item]) { xs.len(); }\npub fn tuple(xs: (Item, u8)) { xs.len(); }\npub fn single(x: &(Item)) { x.len(); }\n"},
        ["src/svc.rs::single>src/item.rs::Item.len"]),
    "ts_array_is_not_its_element": ({**TS,
        "src/i.ts": "export class Item { filter() {} }\n",
        "src/m.ts": "import { Item } from './i';\nexport class M {\n  items: Item[] = [];\n  own() { this.items.filter(); }\n}\nexport function param(xs: Item[]) { xs.filter(); }\nexport function ro(xs: readonly Item[]) { xs.filter(); }\nexport function one(x: Item) { x.filter(); }\n"},
        ["src/m.ts::one>src/i.ts::Item.filter"]),
    "ts_union_names_one_type_only_beside_null": ({**TS,
        "src/ab.ts": "export class A { save() {} }\nexport class B { save() {} }\n",
        "src/m.ts": "import { A, B } from './ab';\nexport function both(x: A | B) { x.save(); }\nexport function nul(x: A | null) { x.save(); }\nexport function undef(x: undefined | A) { x.save(); }\nexport function gen(x: Map<A | B, B>) { x.save(); }\n"},
        ["src/m.ts::nul>src/ab.ts::A.save", "src/m.ts::undef>src/ab.ts::A.save"]),
    "java_array_is_not_its_element": ({**JV,
        J + "p/It.java": "package p;\npublic class It { public boolean equals(Object o) { return true; } }\n",
        J + "p/A.java": "package p;\npublic class A {\n  It[] f;\n  It g[];\n  void param(It[] xs) { xs.equals(null); }\n  void old(It xs[]) { xs.equals(null); }\n  void varargs(It... xs) { xs.equals(null); }\n  void local() { It[] xs = null; xs.equals(null); }\n  void oldLocal() { It xs[] = null; xs.equals(null); }\n  void field() { f.equals(null); this.f.equals(null); g.equals(null); }\n  void one(It x) { x.equals(null); }\n}\n"},
        [J + "p/A.java::A.one>" + J + "p/It.java::It.equals"]),
    "rust_glob_through_use": ({**CARGO,
        "src/lib.rs": "pub mod models;\npub mod svc;\n",
        "src/models.rs": "pub fn load() {}\n",
        "src/svc.rs": "use m::*;\nuse crate::models as m;\nuse serde::*;\npub fn go() { load(); }\n"},
        ["src/svc.rs::go>src/models.rs::load"]),
    "rust_cfg_past_a_comment": ({**CARGO,
        "src/lib.rs": "mod fast;\n#[cfg(a)]\n/// doc\nuse crate::fast::hash;\n#[cfg(not(a))] /* slow */\n// own\nfn hash() {}\npub fn go() { hash(); }\n",
        "src/fast.rs": "pub fn hash() {}\n"},
        []),
    "rust_field_typed_by_the_struct_parameter": ({**CARGO,
        "src/lib.rs": "pub mod a;\npub mod svc;\n",
        "src/a.rs": "pub struct Item;\nimpl Item { pub fn len(&self) {} }\npub struct Bx<Item: Clone> { pub it: Item }\npub struct By<T> { pub it: Item, pub t: T }\n",
        "src/svc.rs": "use crate::a::{Bx, By};\npub fn param(b: &Bx<u8>) { b.it.len(); }\npub fn real(b: &By<u8>) { b.it.len(); }\n"},
        ["src/svc.rs::real>src/a.rs::Item.len"]),
    "ts_exported_value": ({**TS,
        "src/api.ts": "export class Api { get() {} }\n",
        "src/a.ts": "import { Api } from './api';\nclass Own { get() {} }\nexport const api = new Api();\nexport const typed: Own = make();\nconst inner = new Own();\nexport { inner as renamed };\nexport const list: Api[] = [];\nexport const plain = make();\n",
        "src/m.ts": "import { api, typed, renamed, list, plain } from './a';\nclass Api { get() {} }\nexport function one() { api.get(); }\nexport function two() { typed.get(); }\nexport function three() { renamed.get(); }\nexport function four() { list.get(); plain.get(); }\nexport function five(api: number) { api.get(); }\n"},
        ["src/m.ts::one>src/api.ts::Api.get", "src/m.ts::two>src/a.ts::Own.get",
         "src/m.ts::three>src/a.ts::Own.get"]),
    "ts_exported_value_as_default": ({**TS,
        "src/a.ts": "export class Api { get() {} }\nexport default new Api();\n",
        "src/b.ts": "import { Api } from './a';\nconst inst = new Api();\nexport default inst;\n",
        "src/c.ts": "import { Api } from 'outside';\nexport default new Api();\n",
        "src/m.ts": "import a from './a';\nimport b from './b';\nimport c from './c';\nexport function one() { a.get(); }\nexport function two() { b.get(); }\nexport function three() { c.get(); }\n"},
        ["src/m.ts::one>src/a.ts::Api.get", "src/m.ts::two>src/a.ts::Api.get"]),
    "js_exported_value_required": ({**TS,
        "src/a.js": "class Api { get() {} }\nconst api = new Api();\nmodule.exports = { api };\n",
        "src/m.js": "const { api } = require('./a');\nfunction go() { api.get(); }\n"},
        ["src/m.js::go>src/a.js::Api.get"]),
    "js_require_destructure_default": ({**TS,
        "src/a.js": "function f() {}\nfunction g() {}\nmodule.exports = { f, g };\n",
        "src/m.js": "const { f = noop, g: h = noop } = require('./a');\nfunction one() { f(); }\nfunction two() { h(); }\n"},
        ["src/m.js::one>src/a.js::f", "src/m.js::two>src/a.js::g"]),
}


@pytest.mark.parametrize(("files", "expected"), CASES.values(), ids=list(CASES))
def test_call_scope_edges(files: dict[str, str], expected: list[str], tmp_path: Path) -> None:
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    scan = ProjectScanner().scan(tmp_path, name="d")

    actual = {f"{e.caller_path}>{e.callee_path}" for e in scan.call_edges}
    assert actual == set(expected)


CAPPED = {
    "cpp_open_header": ({
        "m.cpp": '#include "inc/a.hpp"\n#include "inc/b.hpp"\nvoid run() { grab(1L); }\n',
        "inc/a.hpp": "inline void grab(int x) {}\n",
        "inc/b.hpp": "inline void grab(long x) {}\n"}, 2),
    "rust_glob": ({**CARGO,
        "src/lib.rs": "mod deep;\nuse crate::deep::a::*;\nuse crate::deep::b::*;\npub fn run() { grab(); }\n",
        "src/deep/mod.rs": "pub mod a;\npub mod b;\n",
        "src/deep/a.rs": "fn grab() {}\n",
        "src/deep/b.rs": "pub fn grab() {}\n"}, 2),
    "cpp_type_method": ({
        "m.cpp": '#include "inc/a.hpp"\n#include "inc/b.hpp"\nvoid run(two::Box x) { x.open(); }\n',
        "inc/a.hpp": "namespace one { class Box { public: void open() {} }; }\n",
        "inc/b.hpp": "namespace two { class Box { public: void open() {} }; }\n"}, 3),
    "java_top_level_type_past_cap": ({
        "Use.java": "package p;\npublic class Use {\n  void go() {\n    Config c = null;\n    c.load();\n  }\n}\n",
        "p/a.java": "package p;\npublic class Config { public void load() {} }\n",
        "p/b.java": "package p;\npublic class Config { public void load() {} }\n"}, 4),
    "go_package_function": ({**GO,
        "p/0use.go": "package p\n\nfunc Run() { grab() }\n",
        "p/a.go": "//go:build linux\n\npackage p\n\nfunc grab() {}\n",
        "p/b.go": "//go:build windows\n\npackage p\n\nfunc grab() {}\n"}, 2),
    "kotlin_package_function": ({**KT,
        "p/0use.kt": "package p\n\nfun run() { grab(1L) }\n",
        "p/a.kt": "package p\n\nfun grab(x: Int) {}\n",
        "p/b.kt": "package p\n\nfun grab(x: Long) {}\n"}, 2),
    "rust_qualified_type": ({**CARGO,
        "src/a.rs": "pub mod a0 {}\npub fn grab() {}\n",
        "src/b.rs": "pub struct Config;\nimpl Config { pub fn load(&self) {} }\n",
        "src/a_use.rs": "use crate::b;\npub fn run(c: &b::Config) { c.load(); }\n",
        "src/lib.rs": "pub mod a;\npub mod a_use;\npub mod b;\n"}, 2),
}


@pytest.mark.parametrize(("files", "limit"), list(CAPPED.values()), ids=list(CAPPED))
def test_a_file_past_the_symbol_cap_never_leaves_a_false_single_match(
    files: dict[str, str], limit: int, tmp_path: Path
) -> None:
    """#1487 stores no functions for files past the cap: the match left over may be the wrong one."""
    for rel, content in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    scan = ProjectScanner().scan(tmp_path, name="d", max_symbols=limit)

    stored = {s.file_path for s in scan.symbols}
    assert any("/a." in f for f in stored) and not any("/b." in f for f in stored)
    assert [f"{e.caller_path}>{e.callee_path}" for e in scan.call_edges] == []
