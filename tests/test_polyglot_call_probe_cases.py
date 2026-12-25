"""Call-resolution probe cases for the polyglot Tree-sitter scanner.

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

CASES = {
    "c_static_inline_header": ({'util.h': '#ifndef UTIL_H\n#define UTIL_H\nstatic inline int clamp(int v, int lo, int hi) {\n  return v < lo ? lo : v > hi ? hi : v;\n}\n#endif\n', 'main.c': '#include "util.h"\nint run(int v) { return clamp(v, 0, 10); }\n'}, ['main.c::run>util.h::clamp']),
    "cpp_static_inline_hpp": ({'util.hpp': '#pragma once\nstatic inline int clampi(int v) { return v; }\ninline int twice(int v) { return 2 * v; }\n', 'main.cpp': '#include "util.hpp"\nint run(int v) { return clampi(v) + twice(v); }\n'}, ['main.cpp::run>util.hpp::clampi', 'main.cpp::run>util.hpp::twice']),
    "c_test_includes_c": ({'parser.c': "static int parse_digit(char c) { return c - '0'; }\nint parse(const char *s) { return parse_digit(*s); }\n", 'test_parser.c': '#include "parser.c"\nvoid test_digit(void) { parse_digit(\'1\'); }\n'}, ['parser.c::parse>parser.c::parse_digit', 'test_parser.c::test_digit>parser.c::parse_digit']),
    "c_header_companion": ({'list.h': 'struct list;\nint list_len(struct list *l);\n', 'list.c': '#include "list.h"\nint list_len(struct list *l) { return 0; }\n', 'main.c': '#include "list.h"\nint main(void) { return list_len(0); }\n'}, ['main.c::main>list.c::list_len']),
    "rust_chained_use": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'pub mod models;\npub mod svc;\n', 'src/models.rs': 'pub struct User;\nimpl User { pub fn new() -> User { User } }\n', 'src/svc.rs': 'use crate::models;\nuse models::User;\npub fn run() { User::new(); }\n'}, ['src/svc.rs::run>src/models.rs::User.new']),
    "rust_mod_path_call": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'pub mod config;\npub mod svc;\n', 'src/config.rs': 'pub struct Config;\nimpl Config { pub fn load() -> Self { Config } }\npub fn read() {}\n', 'src/svc.rs': 'use crate::config;\npub fn run() { config::read(); let c = config::Config::load(); }\n'}, ['src/svc.rs::run>src/config.rs::Config.load', 'src/svc.rs::run>src/config.rs::read']),
    "rust_tests_mod": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'pub mod calc;\n', 'src/calc.rs': 'pub struct Calc;\nimpl Calc { pub fn new() -> Self { Calc }\n pub fn add(&self) {} }\npub fn total() {}\n#[cfg(test)]\nmod tests {\n    use super::*;\n    #[test]\n    fn works() { let c: Calc = Calc::new(); c.add(); total(); }\n}\n'}, ['src/calc.rs::works>src/calc.rs::Calc.add', 'src/calc.rs::works>src/calc.rs::Calc.new', 'src/calc.rs::works>src/calc.rs::total']),
    "rust_tests_super_item": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'pub mod calc;\n', 'src/calc.rs': 'use crate::prelude::*;\npub struct Calc;\nimpl Calc { pub fn new() -> Self { Calc } }\npub fn total() {}\n#[cfg(test)]\nmod tests {\n    use super::{total, Calc};\n    #[test]\n    fn works() { Calc::new(); total(); }\n}\n', 'src/prelude.rs': 'pub fn p() {}\n'}, ['src/calc.rs::works>src/calc.rs::Calc.new', 'src/calc.rs::works>src/calc.rs::total']),
    "ts_default_renamed_fn": ({'package.json': '{}', 'src/server.ts': 'export default function createServer() {}\n', 'src/main.ts': "import makeServer from './server';\nexport function main() { makeServer(); }\n"}, ['src/main.ts::main>src/server.ts::createServer']),
    "ts_default_class_other_name": ({'package.json': '{}', 'src/store.ts': 'export default class Store {\n  static open() {}\n}\n', 'src/main.ts': "import AppStore from './store';\nexport function main() { AppStore.open(); }\n"}, ['src/main.ts::main>src/store.ts::Store.open']),
    "js_require_member": ({'package.json': '{}', 'lib/x.js': 'function foo() {}\nmodule.exports = { foo };\n', 'lib/y.js': "const foo = require('./x').foo;\nfunction run() { foo(); }\n"}, ['lib/y.js::run>lib/x.js::foo']),
    "ts_named_import": ({'package.json': '{}', 'src/x.ts': 'export const foo = () => 1;\n', 'src/y.ts': "import { foo } from './x';\nexport class Y { run() { return foo(); } }\n"}, ['src/y.ts::Y.run>src/x.ts::foo']),
    "java_other_object_field": ({'pom.xml': '<project/>', 'src/x/Http.java': 'package x;\npublic class Http { public void send() {} }\n', 'src/y/Svc.java': 'package y;\nimport x.Http;\nimport ext.Session;\npublic class Svc {\n  private Http client;\n  public void go(Session session) { session.client.send(); }\n}\n'}, []),
    "java_fqn_conflict": ({'pom.xml': '<project/>', 'src/x/Foo.java': 'package x;\npublic class Foo { public static void create() {} }\n', 'src/z/Foo.java': 'package z;\npublic class Foo { public static void create() {} }\n', 'src/y/Svc.java': 'package y;\nimport x.Foo;\npublic class Svc {\n  public void go() { z.Foo.create(); }\n}\n'}, ['src/y/Svc.java::Svc.go>src/z/Foo.java::Foo.create']),
    "java_fqn_external_conflict": ({'pom.xml': '<project/>', 'src/x/Files.java': 'package x;\npublic class Files { public static void delete(Object o) {} }\n', 'src/y/Svc.java': 'package y;\nimport x.Files;\npublic class Svc {\n  public void go(Object p) { java.nio.file.Files.delete(p); }\n}\n'}, []),
    "java_nested_type": ({'pom.xml': '<project/>', 'src/x/O.java': 'package x;\npublic class O { public static class B { public static void mk() {} } }\n', 'src/y/S.java': 'package y;\nimport x.O;\npublic class S { public void go() { O.B.mk(); } }\n'}, ['src/y/S.java::S.go>src/x/O.java::B.mk']),
    "java_static_import": ({'pom.xml': '<project/>', 'src/x/U.java': 'package x;\npublic class U { public static String low(String s) { return s; } }\n', 'src/y/S.java': 'package y;\nimport static x.U.low;\npublic class S { public void go() { low("a"); } }\n'}, ['src/y/S.java::S.go>src/x/U.java::U.low']),
    "java_star_import_typed": ({'pom.xml': '<project/>', 'src/x/U.java': 'package x;\npublic class U { public String low(String s) { return s; } }\n', 'src/y/S.java': 'package y;\nimport x.*;\npublic class S { private U u; public void go() { u.low("a"); U.low("b"); } }\n'}, ['src/y/S.java::S.go>src/x/U.java::U.low']),
    "kt_extension_vs_inherited": ({'build.gradle.kts': '// g\n', 'src/a/Ext.kt': 'package a\n\nfun Repo.find(id: Int) {}\n', 'src/a/Svc.kt': 'package a\n\nclass Svc : ext.Base() {\n    fun go() { find(1) }\n}\n'}, []),
    "kt_private_toplevel_other_file": ({'build.gradle.kts': '// g\n', 'src/a/A.kt': 'package a\n\nprivate fun norm(s: String) = s\nfun useA() = norm("a")\n', 'src/a/B.kt': 'package a\n\nimport ext.*\n\nfun useB() = norm("b")\n'}, ['src/a/A.kt::useA>src/a/A.kt::norm']),
    "go_version_dir": ({'go.mod': 'module ex.com/d\n\ngo 1.22\n', 'store/v2/store.go': 'package store\n\nfunc Open() {}\n', 'api/api.go': 'package api\n\nimport "ex.com/d/store/v2"\n\nfunc Run() {\n\tstore.Open()\n}\n'}, ['api/api.go::Run>store/v2/store.go::Open']),
    "go_external_vs_local_type": ({'go.mod': 'module ex.com/d\n\ngo 1.22\n', 'client/client.go': 'package client\n\ntype Client struct{}\n\nfunc (c *Client) Do() {}\n', 'api/api.go': 'package api\n\nimport (\n\t"github.com/x/redis"\n\n\t"ex.com/d/client"\n)\n\nfunc Run(c *redis.Client, d *client.Client) {\n\tc.Do()\n}\n'}, []),
    "go_ext_dash_pkg": ({'go.mod': 'module ex.com/d\n\ngo 1.22\n', 'api/api.go': 'package api\n\nimport "github.com/x/go-redis"\n\ntype Client struct{}\n\nfunc (c *Client) Do() {}\n\nfunc Run(c *redis.Client) {\n\tc.Do()\n}\n'}, []),
    "go_workspace_submodule": ({'svc/go.mod': 'module ex.com/svc\n\ngo 1.22\n', 'svc/store/store.go': 'package store\n\ntype Store struct{}\n\nfunc New() *Store { return nil }\n\nfunc (s *Store) Get() {}\n', 'svc/api/api.go': 'package api\n\nimport "ex.com/svc/store"\n\nfunc Run(st *store.Store) {\n\tstore.New()\n\tst.Get()\n}\n'}, ['svc/api/api.go::Run>svc/store/store.go::New', 'svc/api/api.go::Run>svc/store/store.go::Store.Get']),
    "go_test_internal": ({'go.mod': 'module ex.com/d\n\ngo 1.22\n', 'store/store.go': 'package store\n\ntype Store struct{}\n\nfunc New() *Store { return nil }\n\nfunc (s *Store) Get() {}\n', 'store/store_test.go': 'package store\n\nimport "testing"\n\nfunc TestGet(t *testing.T) {\n\tvar s *Store = New()\n\ts.Get()\n}\n'}, ['store/store_test.go::TestGet>store/store.go::New', 'store/store_test.go::TestGet>store/store.go::Store.Get']),
    "go_test_external_pkg": ({'go.mod': 'module ex.com/d\n\ngo 1.22\n', 'store/store.go': 'package store\n\ntype Store struct{}\n\nfunc New() *Store { return nil }\n', 'store/store_test.go': 'package store_test\n\nimport (\n\t"testing"\n\n\t"ex.com/d/store"\n)\n\nfunc TestNew(t *testing.T) { store.New() }\n'}, ['store/store_test.go::TestNew>store/store.go::New']),
    "go_test_dot_import": ({'go.mod': 'module ex.com/d\n\ngo 1.22\n', 'store/store.go': 'package store\n\nfunc New() {}\n', 'store/store_test.go': 'package store_test\n\nimport (\n\t"testing"\n\n\t. "ex.com/d/store"\n)\n\nfunc TestNew(t *testing.T) { New() }\n'}, ['store/store_test.go::TestNew>store/store.go::New']),
    "go_ignore_main_gen": ({'go.mod': 'module ex.com/d\n\ngo 1.22\n', 'store/a_gen.go': '//go:build ignore\n\npackage main\n\nfunc main() {}\n', 'store/store.go': 'package store\n\nfunc New() {}\n', 'api/api.go': 'package api\n\nimport "ex.com/d/store"\n\nfunc Run() { store.New() }\n'}, ['api/api.go::Run>store/store.go::New']),
    "go_type_method_in_pkg_sibling": ({'go.mod': 'module ex.com/d\n\ngo 1.22\n', 'store/types.go': 'package store\n\ntype Store struct{}\n', 'store/get.go': 'package store\n\nfunc (s *Store) Get() {}\n', 'api/api.go': 'package api\n\nimport "ex.com/d/store"\n\nfunc Run(st *store.Store) { st.Get() }\n'}, ['api/api.go::Run>store/get.go::Store.Get']),
    "go_embedded_generic": ({'go.mod': 'module ex.com/d\n\ngo 1.22\n', 'cache/cache.go': 'package cache\n\ntype Cache[K comparable] struct{}\n\nfunc (c *Cache[K]) Get(k K) {}\n\nfunc New[K comparable]() *Cache[K] { return nil }\n', 'api/api.go': 'package api\n\nimport "ex.com/d/cache"\n\nfunc Run(c *cache.Cache[string]) { c.Get("a") }\n'}, ['api/api.go::Run>cache/cache.go::Cache.Get']),
    "rust_cfg_root_fn": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'mod fast;\n#[cfg(feature = "simd")]\nuse fast::hash;\n#[cfg(not(feature = "simd"))]\nfn hash() {}\npub fn go() { hash(); }\n', 'src/fast.rs': 'pub fn hash() {}\n'}, []),
    "rust_cfg_two_uses": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': '#[cfg(unix)]\nmod unix;\n#[cfg(windows)]\nmod windows;\n#[cfg(unix)]\nuse unix::run;\n#[cfg(windows)]\nuse windows::run;\npub fn go() { run(); }\n', 'src/unix.rs': 'pub fn run() {}\n', 'src/windows.rs': 'pub fn run() {}\n'}, []),
    "rust_cfg_ext_and_repo": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'mod shim;\n#[cfg(feature = "std")]\nuse libm::floor;\n#[cfg(not(feature = "std"))]\nuse shim::floor;\npub fn go() { floor(); }\n', 'src/shim.rs': 'pub fn floor() {}\n'}, []),
    "rust_std_process_fn": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'use std::process;\npub fn process() {}\npub fn go() { process(); process::exit(1); }\n'}, ['src/lib.rs::go>src/lib.rs::process']),
    "rust_std_process_fn_in_mod": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'pub mod a {\n use std::process;\n pub fn process() {}\n pub fn go() { process(); process::exit(1); }\n}\n'}, ['src/lib.rs::go>src/lib.rs::process']),
    "rust_enum_mod_same_name": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'mod parse;\npub use parse::parse;\npub fn go() { parse(); parse::other(); }\n', 'src/parse.rs': 'pub fn parse() {}\npub fn other() {}\n'}, ['src/lib.rs::go>src/parse.rs::other', 'src/lib.rs::go>src/parse.rs::parse']),
    "rust_inline_super_alias_noglob": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'pub fn helper() {}\n#[cfg(test)]\nmod tests {\n    use super::helper as h;\n    fn t() { h(); }\n}\n'}, ['src/lib.rs::t>src/lib.rs::helper']),
    "rust_external_import_same_type_in_repo": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'pub mod http;\npub mod svc;\n', 'src/http.rs': 'pub struct Client;\nimpl Client { pub fn new() {} pub fn get(&self) {} }\npub fn x() {}\n', 'src/svc.rs': 'use reqwest::Client;\nuse crate::http::x;\npub fn go(c: &Client) { Client::new(); c.get(); x(); }\n'}, ['src/svc.rs::go>src/http.rs::x']),
    "rust_bin_uses_lib_and_mod": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/main.rs': 'mod store;\nmod cli;\nuse store::{Store, open};\nuse cli::run;\nfn main() { let s: Store = open(); s.get(); run(); }\n', 'src/store.rs': 'pub struct Store;\nimpl Store { pub fn get(&self) {} }\npub fn open() -> Store { Store }\n', 'src/cli.rs': 'pub fn run() {}\n'}, ['src/main.rs::main>src/cli.rs::run', 'src/main.rs::main>src/store.rs::Store.get', 'src/main.rs::main>src/store.rs::open']),
    "cpp_using_ns": ({'db.hpp': 'namespace db {\nint version() { return 1; }\n}\n', 'm.cpp': '#include "db.hpp"\nusing namespace db;\nint run() { return version(); }\n'}, ['m.cpp::run>db.hpp::version']),
    "c_macro_guard_static": ({'u.h': 'static int once(void) { return 1; }\n', 'm.c': '#include "u.h"\nint run(void) { return once(); }\n'}, ['m.c::run>u.h::once']),
    "go_same_pkg_call": ({'go.mod': 'module ex.com/d\n\ngo 1.22\n', 'app/util.go': 'package app\n\nfunc parse() {}\n', 'app/run.go': 'package app\n\nfunc Run() { parse() }\n'}, ['app/run.go::Run>app/util.go::parse']),
    "kt_with_receiver": ({'build.gradle.kts': '// g\n', 'src/a/U.kt': 'package a\n\nfun save() {}\n', 'src/a/R.kt': 'package a\n\nimport ext.Repo\n\nfun run(repo: Repo) {\n    with(repo) { save() }\n}\n'}, []),
    "kt_inherited_framework": ({'build.gradle.kts': '// g\n', 'src/a/Dialogs.kt': 'package a\n\nimport android.app.Dialog\n\nfun Dialog.finish() { dismiss() }\n', 'src/a/MainActivity.kt': 'package a\n\nimport android.app.Activity\n\nclass MainActivity : Activity() {\n    fun close() { finish() }\n}\n'}, []),
    "kt_same_pkg_call": ({'build.gradle.kts': '// g\n', 'src/a/U.kt': 'package a\n\nfun refresh() {}\n', 'src/a/R.kt': 'package a\n\nfun run() { refresh() }\n'}, ['src/a/R.kt::run>src/a/U.kt::refresh']),
    "rust_glob_types": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'pub mod a;\npub mod b;\n', 'src/a.rs': 'pub struct A;\nimpl A { pub fn new() -> A { A } pub fn go(&self) {} }\n', 'src/b.rs': 'use crate::a::*;\npub fn run(x: &A) { A::new(); x.go(); }\n'}, ['src/b.rs::run>src/a.rs::A.go', 'src/b.rs::run>src/a.rs::A.new']),
    "rust_super_chain": ({'Cargo.toml': '[package]\nname="d"\nversion="0.1.0"\nedition="2021"\n', 'src/lib.rs': 'pub mod x;\npub mod util;\n', 'src/util.rs': 'pub fn u() {}\n', 'src/x/mod.rs': 'pub mod y;\n', 'src/x/y.rs': 'use super::super::util;\npub fn run() { util::u(); super::super::util::u(); }\n'}, ['src/x/y.rs::run>src/util.rs::u']),
    "cpp_static_method_in_header": ({'m.hpp': 'class M {\npublic:\n  static int mk() { return 1; }\n};\n', 'n.cpp': '#include "m.hpp"\nint run() { return M::mk(); }\n'}, ['n.cpp::run>m.hpp::M.mk']),
    "c_static_same_file": ({'m.c': 'static int h(void) { return 1; }\nint run(void) { return h(); }\n'}, ['m.c::run>m.c::h']),
    "cpp_static_overload_hides_extern": ({'cal.h': 'int clipped( int d );\n', 'cal.cpp': '#include "cal.h"\nstatic int clipped( int n, int t ) { return n + t; }\nint clipped( int d ) { return clipped( d, 1 ); }\n', 'msg.cpp': '#include "cal.h"\nint show() { return clipped( 3 ); }\n'}, ['msg.cpp::show>cal.cpp::clipped']),
    "kt_inherited_vs_toplevel": ({'build.gradle.kts': '// g\n', 'src/a/Base.kt': 'package a\n\nopen class Base {\n    fun log(s: String) {}\n}\n', 'src/a/Logs.kt': 'package a\n\nfun log(s: String) {}\n', 'src/a/Svc.kt': 'package a\n\nclass Svc : Base() {\n    fun go() { log("x") }\n}\n'}, []),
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
