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
