"""Unit tests for the pure-Python Tree-sitter polyglot scanner (#1077).

Covers Tier-1 non-Python languages: TypeScript/JS, Kotlin, Java, Go, and Rust,
including deterministic ImportEdge, SymbolEntry, CallEdge, and end-to-end
ProjectScanner().scan(...) integration.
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


def test_typescript_repo_extracts_imports_symbols_calls_and_tests(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        '{"name": "demo-ts", "scripts": {"test": "vitest run"}}\n',
        encoding="utf-8",
    )
    src = tmp_path / "src"
    src.mkdir()
    (src / "ledger.ts").write_text(
        "export function recordEntry(account: string, cents: number): number {\n"
        "  return cents;\n"
        "}\n",
        encoding="utf-8",
    )
    (src / "service.ts").write_text(
        'import { recordEntry } from "./ledger";\n\n'
        "export class PaymentService {\n"
        "  charge(account: string, cents: number): number {\n"
        "    return recordEntry(account, cents);\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (src / "ledger.test.ts").write_text(
        'import { recordEntry } from "./ledger";\n\n'
        "export function testLedger(): void {\n"
        '  recordEntry("acct-1", 500);\n'
        "}\n",
        encoding="utf-8",
    )

    scan = ProjectScanner().scan(tmp_path, name="demo-ts")

    imports = {(e.source_path, e.target_path) for e in scan.imports}
    assert ("src/service.ts", "src/ledger.ts") in imports
    assert ("src/ledger.test.ts", "src/ledger.ts") in imports

    syms = {(s.file_path, s.parent, s.name, s.kind) for s in scan.symbols}
    assert ("src/ledger.ts", "", "recordEntry", "function") in syms
    assert ("src/service.ts", "", "PaymentService", "class") in syms
    assert ("src/service.ts", "PaymentService", "charge", "method") in syms

    calls = {(c.caller_path, c.callee_path) for c in scan.call_edges}
    assert ("src/service.ts::PaymentService.charge", "src/ledger.ts::recordEntry") in calls


def test_kotlin_repo_extracts_imports_symbols_and_calls(tmp_path: Path) -> None:
    (tmp_path / "build.gradle.kts").write_text("// gradle\n", encoding="utf-8")
    kt_dir = tmp_path / "src" / "main" / "kotlin" / "com" / "demo"
    kt_dir.mkdir(parents=True)
    (kt_dir / "TokenStore.kt").write_text(
        "package com.demo\n\n"
        "class TokenStore {\n"
        "    fun verify(token: String): Boolean = token.isNotEmpty()\n"
        "}\n",
        encoding="utf-8",
    )
    (kt_dir / "AuthService.kt").write_text(
        "package com.demo\n\n"
        "import com.demo.TokenStore\n\n"
        "class AuthService(private val store: TokenStore) {\n"
        "    fun authenticate(token: String): Boolean {\n"
        "        return store.verify(token)\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    scan = ProjectScanner().scan(tmp_path, name="demo-kt")

    imports = {(e.source_path, e.target_path) for e in scan.imports}
    assert (
        "src/main/kotlin/com/demo/AuthService.kt",
        "src/main/kotlin/com/demo/TokenStore.kt",
    ) in imports

    syms = {(s.file_path, s.parent, s.name, s.kind) for s in scan.symbols}
    assert ("src/main/kotlin/com/demo/TokenStore.kt", "", "TokenStore", "class") in syms
    assert ("src/main/kotlin/com/demo/TokenStore.kt", "TokenStore", "verify", "method") in syms
    assert ("src/main/kotlin/com/demo/AuthService.kt", "AuthService", "authenticate", "method") in syms

    calls = {(c.caller_path, c.callee_path) for c in scan.call_edges}
    assert (
        "src/main/kotlin/com/demo/AuthService.kt::AuthService.authenticate",
        "src/main/kotlin/com/demo/TokenStore.kt::TokenStore.verify",
    ) in calls


def test_go_repo_extracts_imports_symbols_and_calls(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")
    ledger_dir = tmp_path / "ledger"
    ledger_dir.mkdir()
    (ledger_dir / "ledger.go").write_text(
        "package ledger\n\n"
        "func RecordEntry(cents int) int {\n"
        "    return cents\n"
        "}\n",
        encoding="utf-8",
    )
    (ledger_dir / "ledger_test.go").write_text(
        "package ledger\n\n"
        "import \"testing\"\n\n"
        "func TestRecordEntry(t *testing.T) {\n"
        "    _ = RecordEntry(100)\n"
        "}\n",
        encoding="utf-8",
    )
    svc_dir = tmp_path / "service"
    svc_dir.mkdir()
    (svc_dir / "service.go").write_text(
        "package service\n\n"
        'import "example.com/demo/ledger"\n\n'
        "func Charge(cents int) int {\n"
        "    return ledger.RecordEntry(cents)\n"
        "}\n",
        encoding="utf-8",
    )

    scan = ProjectScanner().scan(tmp_path, name="demo-go")

    imports = {(e.source_path, e.target_path) for e in scan.imports}
    assert ("service/service.go", "ledger/ledger.go") in imports
    assert ("ledger/ledger_test.go", "ledger/ledger.go") in imports

    syms = {(s.file_path, s.name, s.kind) for s in scan.symbols}
    assert ("ledger/ledger.go", "RecordEntry", "function") in syms
    assert ("service/service.go", "Charge", "function") in syms

    calls = {(c.caller_path, c.callee_path) for c in scan.call_edges}
    assert ("service/service.go::Charge", "ledger/ledger.go::RecordEntry") in calls


def test_rust_repo_extracts_imports_symbols_and_calls(tmp_path: Path) -> None:
    (tmp_path / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    src = tmp_path / "src"
    src.mkdir()
    (src / "ledger.rs").write_text(
        "pub fn record_entry(cents: i64) -> i64 {\n"
        "    cents\n"
        "}\n",
        encoding="utf-8",
    )
    (src / "service.rs").write_text(
        "use crate::ledger::record_entry;\n\n"
        "pub struct Billing;\n\n"
        "impl Billing {\n"
        "    pub fn charge(&self, cents: i64) -> i64 {\n"
        "        record_entry(cents)\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    scan = ProjectScanner().scan(tmp_path, name="demo-rs")

    imports = {(e.source_path, e.target_path) for e in scan.imports}
    assert ("src/service.rs", "src/ledger.rs") in imports

    syms = {(s.file_path, s.parent, s.name, s.kind) for s in scan.symbols}
    assert ("src/ledger.rs", "", "record_entry", "function") in syms
    assert ("src/service.rs", "", "Billing", "class") in syms
    assert ("src/service.rs", "Billing", "charge", "method") in syms

    calls = {(c.caller_path, c.callee_path) for c in scan.call_edges}
    assert ("src/service.rs::Billing.charge", "src/ledger.rs::record_entry") in calls


def test_java_repo_extracts_imports_symbols_and_calls(tmp_path: Path) -> None:
    (tmp_path / "pom.xml").write_text("<project></project>\n", encoding="utf-8")
    jdir = tmp_path / "src" / "main" / "java" / "com" / "demo"
    jdir.mkdir(parents=True)
    (jdir / "Ledger.java").write_text(
        "package com.demo;\n\n"
        "public class Ledger {\n"
        "    public int recordEntry(int cents) { return cents; }\n"
        "}\n",
        encoding="utf-8",
    )
    (jdir / "BillingService.java").write_text(
        "package com.demo;\n\n"
        "import com.demo.Ledger;\n\n"
        "public class BillingService {\n"
        "    private final Ledger ledger = new Ledger();\n"
        "    public int charge(int cents) { return ledger.recordEntry(cents); }\n"
        "}\n",
        encoding="utf-8",
    )

    scan = ProjectScanner().scan(tmp_path, name="demo-java")

    imports = {(e.source_path, e.target_path) for e in scan.imports}
    assert (
        "src/main/java/com/demo/BillingService.java",
        "src/main/java/com/demo/Ledger.java",
    ) in imports

    syms = {(s.file_path, s.parent, s.name, s.kind) for s in scan.symbols}
    assert ("src/main/java/com/demo/Ledger.java", "Ledger", "recordEntry", "method") in syms
    assert ("src/main/java/com/demo/BillingService.java", "BillingService", "charge", "method") in syms

    calls = {(c.caller_path, c.callee_path) for c in scan.call_edges}
    assert (
        "src/main/java/com/demo/BillingService.java::BillingService.charge",
        "src/main/java/com/demo/Ledger.java::Ledger.recordEntry",
    ) in calls


def test_ts_and_go_scans_drive_affected_tests_blast_radius(tmp_path: Path) -> None:
    """Verify scanned TS and Go import edges produce exact affected_tests commands (#1077)."""
    from menhir.infrastructure.structure_queries import StructureGraphWriter

    class _MiniGraph:
        def __init__(self, scan):
            self.files = {
                f.rel_path: {
                    "role": f.role,
                    "stack_root": f.stack_root or ".",
                    "runner": f.test_runner or "",
                }
                for f in scan.files
            }
            self.imports = [(e.source_path, e.target_path) for e in scan.imports]

        def execute(self, query: str, params=None):
            params = params or {}
            q = " ".join(query.split())
            if "OPTIONAL MATCH (t)<-[:IMPORTS]-(i:Entity" in q:
                rows = []
                for tgt in sorted(set(params.get("layer") or [])):
                    meta = self.files.get(tgt)
                    if not meta:
                        continue
                    imps = [i for i, t in self.imports if t == tgt]
                    if not imps:
                        rows.append({"target": tgt, "target_role": meta["role"], "importer_path": None, "importer_role": None})
                    for imp in imps:
                        rows.append({
                            "target": tgt,
                            "target_role": meta["role"],
                            "importer_path": imp,
                            "importer_role": self.files.get(imp, {}).get("role", "file"),
                        })
                return rows
            if "RETURN f.structure_path AS path" in q and "$paths" in q:
                return [{"path": p} for p in (params.get("paths") or []) if p in self.files]
            if "RETURN t.structure_path AS path, t.structure_stack_root AS stack_root" in q:
                return [
                    {
                        "path": p,
                        "stack_root": self.files[p]["stack_root"],
                        "runner": self.files[p]["runner"],
                    }
                    for p in (params.get("paths") or [])
                    if p in self.files and self.files[p]["runner"]
                ]
            return []

    # TypeScript repo
    ts_root = tmp_path / "ts-app"
    (ts_root / "src").mkdir(parents=True)
    (ts_root / "package.json").write_text('{"scripts": {"test": "vitest run"}}\n', encoding="utf-8")
    (ts_root / "src" / "math.ts").write_text("export function add(a: number, b: number) { return a + b; }\n", encoding="utf-8")
    (ts_root / "src" / "math.test.ts").write_text('import { add } from "./math";\nadd(1, 2);\n', encoding="utf-8")
    (ts_root / "src" / "other.test.ts").write_text("export const x = 1;\n", encoding="utf-8")

    ts_scan = ProjectScanner().scan(ts_root, name="ts-app")
    ts_res = StructureGraphWriter(_MiniGraph(ts_scan)).query_affected_tests("ts-app", ["src/math.ts"])
    assert ts_res["test_files"] == ["src/math.test.ts"]
    assert "npm test -- src/math.test.ts" in ts_res["test_command"]

    # Go repo
    go_root = tmp_path / "go-app"
    (go_root / "pkg").mkdir(parents=True)
    (go_root / "go.mod").write_text("module example.com/goapp\n\ngo 1.22\n", encoding="utf-8")
    (go_root / "pkg" / "calc.go").write_text("package pkg\nfunc Add(a, b int) int { return a + b }\n", encoding="utf-8")
    (go_root / "pkg" / "calc_test.go").write_text('package pkg\nimport "testing"\nfunc TestAdd(t *testing.T) { _ = Add(1, 2) }\n', encoding="utf-8")

    go_scan = ProjectScanner().scan(go_root, name="go-app")
    go_res = StructureGraphWriter(_MiniGraph(go_scan)).query_affected_tests("go-app", ["pkg/calc.go"])
    assert go_res["test_files"] == ["pkg/calc_test.go"]
    assert "go test ./pkg" in go_res["test_command"]


def test_c_kernel_style_repo_extracts_headers_symbols_and_cross_file_calls(tmp_path: Path):
    """C / Linux-kernel style repo: #include headers, structs, functions, and sibling .c call edges."""
    (tmp_path / "fs" / "ext4").mkdir(parents=True)
    (tmp_path / "Makefile").write_text("obj-y += fs/ext4/\n", encoding="utf-8")
    (tmp_path / "fs" / "ext4" / "ext4_jbd2.h").write_text(
        """
struct ext4_handle {
    int credits;
};

int ext4_journal_start(struct ext4_handle *h, int nblocks);
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "fs" / "ext4" / "ext4_jbd2.c").write_text(
        """
#include "ext4_jbd2.h"

int ext4_journal_start(struct ext4_handle *h, int nblocks) {
    h->credits = nblocks;
    return nblocks;
}
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "fs" / "ext4" / "inode.c").write_text(
        """
#include "ext4_jbd2.h"

static int ext4_write_inode(struct ext4_handle *h) {
    return ext4_journal_start(h, 4);
}
""".strip()
        + "\n",
        encoding="utf-8",
    )

    result = ProjectScanner().scan(tmp_path, name="linux-ext4-demo")

    import_pairs = {(e.source_path, e.target_path) for e in result.imports}
    assert ("fs/ext4/inode.c", "fs/ext4/ext4_jbd2.h") in import_pairs
    assert ("fs/ext4/inode.c", "fs/ext4/ext4_jbd2.c") in import_pairs

    sym_names = {(s.file_path, s.name, s.kind) for s in result.symbols}
    assert ("fs/ext4/ext4_jbd2.h", "ext4_handle", "class") in sym_names
    assert ("fs/ext4/ext4_jbd2.c", "ext4_journal_start", "function") in sym_names
    assert ("fs/ext4/inode.c", "ext4_write_inode", "function") in sym_names

    call_pairs = {(c.caller_path, c.callee_path) for c in result.call_edges}
    assert ("fs/ext4/inode.c::ext4_write_inode", "fs/ext4/ext4_jbd2.c::ext4_journal_start") in call_pairs


# --- Precision: counterexamples from real repos (#1077 review A/B) ---------------------------
# Each test below is a false edge the first version produced on a real repository. The rule they
# pin: `obj.method()` resolves only when obj's type is known; a method name alone never decides.


def _calls(scan) -> set[tuple[str, str]]:
    return {(c.caller_path, c.callee_path) for c in scan.call_edges}


def test_kotlin_untyped_receiver_is_not_the_callers_own_method(tmp_path: Path) -> None:
    # react-native ReadableMapBuffer: `buffer.getDouble(...)` is java.nio.ByteBuffer, but was
    # attributed to the class's own `getDouble`.
    (tmp_path / "build.gradle.kts").write_text("// gradle\n", encoding="utf-8")
    kt = tmp_path / "src" / "main" / "kotlin" / "demo"
    kt.mkdir(parents=True)
    (kt / "MapBuffer.kt").write_text(
        "package demo\n\n"
        "class MapBuffer(private val buffer: java.nio.ByteBuffer) {\n"
        "    fun readDouble(pos: Int): Double {\n"
        "        return buffer.getDouble(pos)\n"
        "    }\n"
        "    fun getDouble(key: Int): Double = readDouble(key)\n"
        "    fun twice(key: Int): Double = this.getDouble(key) + getDouble(key)\n"
        "}\n",
        encoding="utf-8",
    )

    calls = _calls(ProjectScanner().scan(tmp_path, name="kt-recv"))

    base = "src/main/kotlin/demo/MapBuffer.kt::MapBuffer"
    assert (f"{base}.readDouble", f"{base}.getDouble") not in calls
    # Calls on this object still resolve, explicit and implicit.
    assert (f"{base}.twice", f"{base}.getDouble") in calls
    assert (f"{base}.getDouble", f"{base}.readDouble") in calls


def test_go_struct_field_receiver_resolves_by_declared_type(tmp_path: Path) -> None:
    # sage-wiki: `s.searcher.Search(...)` with `searcher *hybrid.Searcher` went to
    # vectors.Store.Search, the first imported method named Search.
    (tmp_path / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")
    for pkg, typ in (("vectors", "Store"), ("hybrid", "Searcher")):
        (tmp_path / pkg).mkdir()
        (tmp_path / pkg / f"{pkg}.go").write_text(
            f"package {pkg}\n\n"
            f"type {typ} struct{{}}\n\n"
            f"func (x *{typ}) Search(q string) int {{ return len(q) }}\n",
            encoding="utf-8",
        )
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "server.go").write_text(
        "package web\n\n"
        'import (\n    "example.com/demo/hybrid"\n    "example.com/demo/vectors"\n)\n\n'
        "type Server struct {\n"
        "    searcher *hybrid.Searcher\n"
        "    store    *vectors.Store\n"
        "    remote   *http.Client\n"
        "}\n\n"
        "func (s *Server) handleSearch(q string) int {\n"
        "    return s.searcher.Search(q) + s.count()\n"
        "}\n\n"
        "func (s *Server) proxy(q string) int {\n"
        "    return s.remote.Search(q)\n"
        "}\n\n"
        "func (s *Server) count() int { return 0 }\n",
        encoding="utf-8",
    )

    calls = _calls(ProjectScanner().scan(tmp_path, name="go-recv"))

    caller = "web/server.go::Server.handleSearch"
    assert (caller, "hybrid/hybrid.go::Searcher.Search") in calls
    assert (caller, "vectors/vectors.go::Store.Search") not in calls
    # `s.count()` calls a method on the receiver variable `s`.
    assert (caller, "web/server.go::Server.count") in calls
    # `s.remote` is an *http.Client, outside the project: no edge although two imported types
    # define Search. Deterministic, unlike the case above: the old resolver always linked one.
    assert not {callee for c, callee in calls if c == "web/server.go::Server.proxy"}


def test_cpp_qualified_call_resolves_to_the_named_class(tmp_path: Path) -> None:
    # react-native JNI OnLoad: `CatalystInstanceImpl::registerNatives()` went to whichever
    # included class defined a `registerNatives` first.
    (tmp_path / "CMakeLists.txt").write_text("project(demo)\n", encoding="utf-8")
    for cls in ("Catalyst", "Inspector"):
        (tmp_path / f"{cls}.hpp").write_text(
            f"class {cls} {{\n public:\n  static void registerNatives() {{}}\n}};\n",
            encoding="utf-8",
        )
    (tmp_path / "OnLoad.cpp").write_text(
        '#include "Catalyst.hpp"\n#include "Inspector.hpp"\n\n'
        "int JNI_OnLoad() {\n  Catalyst::registerNatives();\n  return 0;\n}\n"
        "int Vendor_OnLoad() {\n  jni::registerNatives();\n  return 0;\n}\n",
        encoding="utf-8",
    )

    calls = _calls(ProjectScanner().scan(tmp_path, name="cpp-qual"))

    assert ("OnLoad.cpp::JNI_OnLoad", "Catalyst.hpp::Catalyst.registerNatives") in calls
    assert ("OnLoad.cpp::JNI_OnLoad", "Inspector.hpp::Inspector.registerNatives") not in calls
    # A namespace outside the project resolves to nothing, not to a same-named method.
    # Deterministic: the old resolver always linked one of the two classes.
    assert not {callee for c, callee in calls if c == "OnLoad.cpp::Vendor_OnLoad"}


def test_ambiguous_untyped_method_call_gets_no_edge(tmp_path: Path) -> None:
    (tmp_path / "pom.xml").write_text("<project></project>\n", encoding="utf-8")
    j = tmp_path / "src" / "main" / "java" / "demo"
    j.mkdir(parents=True)
    for cls in ("Cache", "Store"):
        (j / f"{cls}.java").write_text(
            f"package demo;\n\npublic class {cls} {{\n    public int get(int k) {{ return k; }}\n}}\n",
            encoding="utf-8",
        )
    (j / "Reader.java").write_text(
        "package demo;\n\nimport demo.Cache;\nimport demo.Store;\n\n"
        "public class Reader {\n"
        "    public int read(java.util.function.Supplier<Object> src) {\n"
        "        var thing = src.get();\n"
        "        return thing.get(1);\n"
        "    }\n"
        "}\n",
        encoding="utf-8",
    )

    calls = _calls(ProjectScanner().scan(tmp_path, name="java-ambig"))

    callees = {callee for caller, callee in calls if caller.startswith("src/main/java/demo/Reader.java")}
    assert callees == set()


def test_minified_javascript_is_not_indexed(tmp_path: Path) -> None:
    # menhir's own explorer/static/cytoscape.min.js yielded 60 single-letter symbols.
    (tmp_path / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")
    static = tmp_path / "static"
    static.mkdir()
    body = "".join(f"function f{i}(a){{return a+{i}}}" for i in range(2000))
    (static / "vendor.min.js").write_text(body + "\n", encoding="utf-8")
    (static / "bundle.js").write_text(body + "\n", encoding="utf-8")  # minified, ordinary name
    (static / "app.js").write_text("function start() { return 1; }\n", encoding="utf-8")

    scan = ProjectScanner().scan(tmp_path, name="js-min")

    files_with_symbols = {s.file_path for s in scan.symbols}
    assert files_with_symbols == {"static/app.js"}


def test_java_static_import_call_resolves(tmp_path: Path) -> None:
    # yawn.rip: `import static ...RepositoryUtils.toContainsLike;` then a bare `toContainsLike(x)`.
    (tmp_path / "pom.xml").write_text("<project></project>\n", encoding="utf-8")
    j = tmp_path / "src" / "main" / "java" / "demo"
    j.mkdir(parents=True)
    (j / "RepositoryUtils.java").write_text(
        "package demo;\n\npublic final class RepositoryUtils {\n"
        "    public static String toContainsLike(String s) { return s; }\n}\n",
        encoding="utf-8",
    )
    (j / "SaleRepository.java").write_text(
        "package demo;\n\nimport static demo.RepositoryUtils.toContainsLike;\n\n"
        "public class SaleRepository {\n"
        "    public String count(String name) { return toContainsLike(name); }\n}\n",
        encoding="utf-8",
    )

    calls = _calls(ProjectScanner().scan(tmp_path, name="java-static"))

    assert (
        "src/main/java/demo/SaleRepository.java::SaleRepository.count",
        "src/main/java/demo/RepositoryUtils.java::RepositoryUtils.toContainsLike",
    ) in calls


# --- Ambiguous local names (#1523) -------------------------------------------------------------
# A local name can map to several files (a Go package, a Kotlin package, a Java package). The
# name alone must not pick one of them: the symbol must be identifiable across all of them.


def test_go_package_function_in_first_file_resolves(tmp_path: Path) -> None:
    # `ledger` names both files of the package; only a.go defines RecordEntry, so it resolves.
    (tmp_path / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    (ledger / "a.go").write_text(
        "package ledger\n\nfunc RecordEntry(cents int) int {\n    return cents\n}\n",
        encoding="utf-8",
    )
    (ledger / "b.go").write_text("package ledger\n\ntype Store struct{}\n", encoding="utf-8")
    svc = tmp_path / "service"
    svc.mkdir()
    (svc / "service.go").write_text(
        "package service\n\n"
        'import "example.com/demo/ledger"\n\n'
        "func Charge(cents int) int {\n"
        "    return ledger.RecordEntry(cents)\n"
        "}\n",
        encoding="utf-8",
    )

    scan = ProjectScanner().scan(tmp_path, name="go-ambig-one")

    imports = {(e.source_path, e.target_path) for e in scan.imports}
    assert ("service/service.go", "ledger/a.go") in imports
    assert ("service/service.go", "ledger/b.go") in imports

    assert ("service/service.go::Charge", "ledger/a.go::RecordEntry") in _calls(scan)


def test_go_package_build_variant_functions_get_no_call_edge(tmp_path: Path) -> None:
    # Two files of one package define RecordEntry (build variants): neither is the target.
    (tmp_path / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n", encoding="utf-8")
    ledger = tmp_path / "ledger"
    ledger.mkdir()
    for name, body in (("a_linux.go", "cents"), ("b_darwin.go", "cents + 1")):
        (ledger / name).write_text(
            f"package ledger\n\nfunc RecordEntry(cents int) int {{\n    return {body}\n}}\n",
            encoding="utf-8",
        )
    svc = tmp_path / "service"
    svc.mkdir()
    (svc / "service.go").write_text(
        "package service\n\n"
        'import "example.com/demo/ledger"\n\n'
        "func Charge(cents int) int {\n"
        "    return ledger.RecordEntry(cents)\n"
        "}\n",
        encoding="utf-8",
    )

    scan = ProjectScanner().scan(tmp_path, name="go-ambig-two")

    imports = {(e.source_path, e.target_path) for e in scan.imports}
    assert ("service/service.go", "ledger/a_linux.go") in imports
    assert ("service/service.go", "ledger/b_darwin.go") in imports

    callees = {c for caller, c in _calls(scan) if caller == "service/service.go::Charge"}
    assert callees == set()


def test_kotlin_ambiguous_package_import_resolves_when_one_file_defines_it(
    tmp_path: Path,
) -> None:
    # `import com.x.helper` names the whole package (no file is named helper), so only the one
    # file defining `helper` can be the target.
    (tmp_path / "build.gradle.kts").write_text("// gradle\n", encoding="utf-8")
    kt = tmp_path / "src" / "main" / "kotlin" / "com" / "x"
    kt.mkdir(parents=True)
    (kt / "A.kt").write_text("package com.x\n\nfun helper(v: Int): Int = v\n", encoding="utf-8")
    (kt / "B.kt").write_text("package com.x\n\nfun other(v: Int): Int = v\n", encoding="utf-8")
    (kt / "Caller.kt").write_text(
        "package com.y\n\nimport com.x.helper\n\nfun use(v: Int): Int = helper(v)\n",
        encoding="utf-8",
    )

    scan = ProjectScanner().scan(tmp_path, name="kt-ambig-one")

    caller = "src/main/kotlin/com/x/Caller.kt"
    imports = {(e.source_path, e.target_path) for e in scan.imports}
    assert (caller, "src/main/kotlin/com/x/A.kt") in imports
    assert (caller, "src/main/kotlin/com/x/B.kt") in imports

    assert (f"{caller}::use", "src/main/kotlin/com/x/A.kt::helper") in _calls(scan)


def test_kotlin_ambiguous_package_import_defined_twice_gets_no_call_edge(
    tmp_path: Path,
) -> None:
    # Both package files define `helper`: the name cannot pick one.
    (tmp_path / "build.gradle.kts").write_text("// gradle\n", encoding="utf-8")
    kt = tmp_path / "src" / "main" / "kotlin" / "com" / "x"
    kt.mkdir(parents=True)
    for name in ("A.kt", "B.kt"):
        (kt / name).write_text(
            "package com.x\n\nfun helper(v: Int): Int = v\n", encoding="utf-8"
        )
    (kt / "Caller.kt").write_text(
        "package com.y\n\nimport com.x.helper\n\nfun use(v: Int): Int = helper(v)\n",
        encoding="utf-8",
    )

    scan = ProjectScanner().scan(tmp_path, name="kt-ambig-two")

    caller = "src/main/kotlin/com/x/Caller.kt"
    imports = {(e.source_path, e.target_path) for e in scan.imports}
    assert (caller, "src/main/kotlin/com/x/A.kt") in imports
    assert (caller, "src/main/kotlin/com/x/B.kt") in imports

    assert not {c for caller_sym, c in _calls(scan) if caller_sym == f"{caller}::use"}


def test_kotlin_qualified_call_never_picks_a_top_level_function(tmp_path: Path) -> None:
    # `Foo.create()` with `import com.x.Foo` where the class lives in AFoo.kt: the sibling
    # files' top-level `create` functions are not the method being called.
    (tmp_path / "build.gradle.kts").write_text("// gradle\n", encoding="utf-8")
    kt = tmp_path / "src" / "main" / "kotlin" / "com" / "x"
    kt.mkdir(parents=True)
    (kt / "AFoo.kt").write_text(
        "package com.x\n\nclass Foo {\n    fun other(): Int = 1\n}\n\nfun create(): Int = 10\n",
        encoding="utf-8",
    )
    (kt / "BHelper.kt").write_text("package com.x\n\nfun create(): Int = 20\n", encoding="utf-8")
    (kt / "Caller.kt").write_text(
        "package com.y\n\nimport com.x.Foo\n\n"
        "class Caller {\n    fun run(): Int = Foo.create()\n}\n",
        encoding="utf-8",
    )

    scan = ProjectScanner().scan(tmp_path, name="kt-qual-ambig")

    caller = "src/main/kotlin/com/x/Caller.kt"
    imports = {(e.source_path, e.target_path) for e in scan.imports}
    assert (caller, "src/main/kotlin/com/x/AFoo.kt") in imports
    assert (caller, "src/main/kotlin/com/x/BHelper.kt") in imports

    callees = {c for caller_sym, c in _calls(scan) if caller_sym == f"{caller}::Caller.run"}
    assert callees == set()


def test_java_qualified_call_never_picks_a_sibling_create_method(tmp_path: Path) -> None:
    # `Foo.create()` with `import com.x.Foo` where class Foo has no `create`: a same-named
    # method on another class in the import's files is not the target.
    (tmp_path / "pom.xml").write_text("<project></project>\n", encoding="utf-8")
    j = tmp_path / "src" / "main" / "java" / "com" / "x"
    j.mkdir(parents=True)
    (j / "AFoo.java").write_text(
        "package com.x;\n\n"
        "public class Foo {\n    public int other() { return 1; }\n}\n\n"
        "class FooHelper {\n    static int create() { return 10; }\n}\n",
        encoding="utf-8",
    )
    (j / "Helper.java").write_text(
        "package com.x;\n\n"
        "public class Helper {\n    public static int create() { return 20; }\n}\n",
        encoding="utf-8",
    )
    (j / "Caller.java").write_text(
        "package com.y;\n\nimport com.x.Foo;\n\n"
        "public class Caller {\n    public int run() { return Foo.create(); }\n}\n",
        encoding="utf-8",
    )

    scan = ProjectScanner().scan(tmp_path, name="java-qual-ambig")

    caller = "src/main/java/com/x/Caller.java"
    imports = {(e.source_path, e.target_path) for e in scan.imports}
    assert (caller, "src/main/java/com/x/AFoo.java") in imports
    assert (caller, "src/main/java/com/x/Helper.java") in imports

    callees = {c for caller_sym, c in _calls(scan) if caller_sym == f"{caller}::Caller.run"}
    assert callees == set()


def _signatures(path: str, source: str) -> dict[str, str]:
    from menhir.infrastructure.polyglot_treesitter import extract_polyglot_symbols, lang_for_path

    lang = lang_for_path(path)
    assert lang, path
    symbols, _ = extract_polyglot_symbols(source, path, lang)
    return {symbol.name: symbol.signature for symbol in symbols}


def _require_grammar(path: str) -> None:
    from menhir.infrastructure.polyglot_treesitter import _get_parser, lang_for_path

    lang = lang_for_path(path)
    if not lang or _get_parser(lang) is None:
        pytest.skip(f"tree-sitter grammar for {path} is not installed")


def test_js_signatures_end_where_the_body_begins() -> None:
    _require_grammar("a.js")
    sigs = _signatures(
        "a.js",
        'function f(a) { return "BODY_CANARY"; }\n'
        'function d(a = "{", b = {x: 1}) { return "BODY_CANARY"; }\n'
        'const g = (x) => x + "BODY_CANARY";\n'
        'class C extends B { m(a,\n   b) { return "BODY_CANARY"; } }\n',
    )
    assert sigs["f"] == "function f(a)"
    # A brace inside a default argument must not cut the parameter list early.
    assert sigs["d"] == 'function d(a = "{", b = {x: 1})'
    assert sigs["g"] == "g = (x) =>"
    assert sigs["C"] == "class C extends B"
    assert sigs["m"] == "m(a, b)"
    assert all("BODY_CANARY" not in s for s in sigs.values())


def test_ts_signatures_collapse_multiline_parameters_and_keep_bodyless_fallback() -> None:
    _require_grammar("a.ts")
    sigs = _signatures(
        "a.ts",
        'function f(a: number): string { return "BODY_CANARY"; }\n'
        'const g = (x: number): number => x + 1 + "BODY_CANARY";\n'
        "function multi(\n  a: number,\n  b: string,\n): void { return; }\n"
        "interface I { m(): void; }\n",
    )
    assert sigs["f"] == "function f(a: number): string"
    assert sigs["g"] == "g = (x: number): number =>"
    assert sigs["multi"] == "function multi( a: number, b: string, ): void"
    assert sigs["I"] == "interface I"
    assert all("BODY_CANARY" not in s for s in sigs.values())


def test_kotlin_expression_body_and_interface_method() -> None:
    _require_grammar("a.kt")
    sigs = _signatures(
        "a.kt",
        'fun h() = "BODY_CANARY"\n'
        "fun m(a: Int,\n b: Int): Int { return a }\n"
        "interface Q { fun z(a: Int): Int }\n",
    )
    assert sigs["h"] == "fun h()"
    assert sigs["m"] == "fun m(a: Int, b: Int): Int"
    # No body node: the first-line rule applies.
    assert sigs["z"] == "fun z(a: Int): Int"
    assert all("BODY_CANARY" not in s for s in sigs.values())


def test_rust_and_go_one_line_functions() -> None:
    _require_grammar("a.rs")
    rust = _signatures("a.rs", 'fn r(a: i32) -> i32 { a + 1 /* BODY_CANARY */ }\n')
    assert rust == {"r": "fn r(a: i32) -> i32"}
    _require_grammar("a.go")
    go = _signatures(
        "a.go",
        "package p\n"
        'func G(a int) int { return a /* BODY_CANARY */ }\n'
        "func (x X) Meth(\n  a int,\n) int { return 1 }\n",
    )
    assert go["G"] == "func G(a int) int"
    assert go["Meth"] == "func (x X) Meth( a int, ) int"
    assert all("BODY_CANARY" not in s for s in go.values())


def test_java_abstract_method_falls_back_to_first_line() -> None:
    _require_grammar("a.java")
    sigs = _signatures(
        "a.java",
        'class J { int a(int x) { return x; /* BODY_CANARY */ }\n abstract void b(int y); }\n',
    )
    assert sigs["a"] == "int a(int x)"
    assert sigs["b"] == "abstract void b(int y);"
    assert all("BODY_CANARY" not in s for s in sigs.values())


def test_signature_cap_is_160_characters() -> None:
    _require_grammar("a.js")
    params = ", ".join(f"p{i}" for i in range(80))
    sigs = _signatures("a.js", f"function long({params}) {{ return 1; }}\n")
    assert len(sigs["long"]) == 160


# --- Rust use groups (#1524) --------------------------------------------------------------


def _rust_repo(tmp_path: Path, files: dict[str, str]) -> None:
    (tmp_path / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8"
    )
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _rust_import_targets(tmp_path: Path, source: str) -> set[str]:
    scan = ProjectScanner().scan(tmp_path, name="demo-rs")
    return {e.target_path for e in scan.imports if e.source_path == source}


def _rust_import_names(
    tmp_path: Path, rel_paths: list[str]
) -> dict[str, dict[str, set[str]]]:
    from menhir.infrastructure.polyglot_treesitter import extract_polyglot_imports
    from menhir.infrastructure.project_scanner import FileEntry

    _, names = extract_polyglot_imports(
        tmp_path, [FileEntry(p) for p in rel_paths], lambda p: p.read_text(encoding="utf-8")
    )
    return names


def test_rust_use_group_links_every_member(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": "use crate::{ledger, other};\n\nfn main() {}\n",
            "src/ledger.rs": "pub fn run() {}\n",
            "src/other.rs": "pub fn run() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/main.rs") == {"src/ledger.rs", "src/other.rs"}


def test_rust_use_nested_groups_comments_and_trailing_commas(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": (
                "use crate::{\n"
                "    ledger::{record_entry, totals,}, // ledger members\n"
                "    /* block\n"
                "       comment */ other,\n"
                "};\n\n"
                "fn main() {}\n"
            ),
            "src/ledger.rs": "pub fn record_entry() {}\n",
            "src/ledger/totals.rs": "pub fn sum() {}\n",
            "src/other.rs": "pub fn run() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/main.rs") == {
        "src/ledger.rs",
        "src/ledger/totals.rs",
        "src/other.rs",
    }


def test_rust_use_group_without_a_prefix_uses_each_members_own_root(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/a.rs": "pub fn a() {}\n",
            "src/ledger/mod.rs": "use {crate::a, self::b};\n",
            "src/ledger/b.rs": "pub fn b() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/ledger/mod.rs") == {
        "src/a.rs",
        "src/ledger/b.rs",
    }


def test_rust_use_alias_binds_the_local_name(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": "use crate::ledger::record_entry as rec;\n\nfn main() {\n    rec(1);\n}\n",
            "src/ledger.rs": "pub fn record_entry(cents: i64) -> i64 {\n    cents\n}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/main.rs") == {"src/ledger.rs"}
    names = _rust_import_names(tmp_path, ["src/main.rs", "src/ledger.rs"])
    assert names["src/main.rs"] == {"rec": {"src/ledger.rs"}}


def test_rust_use_self_in_a_group_links_the_module_without_binding_a_name(
    tmp_path: Path,
) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": "use crate::ledger::{self, record_entry};\n\nfn main() {}\n",
            "src/ledger.rs": "pub fn record_entry() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/main.rs") == {"src/ledger.rs"}
    names = _rust_import_names(tmp_path, ["src/main.rs", "src/ledger.rs"])
    assert names["src/main.rs"] == {"record_entry": {"src/ledger.rs"}}


def test_rust_use_repeated_super_walks_up_one_module_per_super(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/a/b/c.rs": "use super::super::x;\n",
            "src/a/x.rs": "pub fn f() {}\n",
            "src/a/b/x.rs": "pub fn g() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/a/b/c.rs") == {"src/a/x.rs"}


def test_rust_super_starts_at_the_files_own_module_dir(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/a/b.rs": "use super::c;\n",
            "src/a/c.rs": "pub fn f() {}\n",
            "src/c.rs": "pub fn g() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/a/b.rs") == {"src/a/c.rs"}


def test_rust_mod_declaration_in_an_integration_test_links_its_module_file(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "tests/it.rs": "mod common;\n\nfn it_works() {}\n",
            "tests/common/mod.rs": "pub fn helper() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "tests/it.rs") == {"tests/common/mod.rs"}


def test_rust_inline_module_super_stays_in_the_files_module_dir(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/ledger.rs": "pub fn record_entry() {}\n\nmod tests {\n    use super::{a, b};\n}\n",
            "src/a.rs": "pub fn a() {}\n",
            "src/b.rs": "pub fn b() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/ledger.rs") == set()


def test_rust_glob_use_in_an_inline_module_links_nothing(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/ledger.rs": "pub fn record_entry() {}\n\nmod tests {\n    use super::*;\n}\n",
            "src/a.rs": "pub fn a() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/ledger.rs") == set()


def test_rust_unclosed_use_group_does_not_break_the_scan(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": "use crate::{a, b;\n\nfn main() {}\n",
            "src/lib.rs": "use crate::ledger;\n",
            "src/ledger.rs": "pub fn run() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/lib.rs") == {"src/ledger.rs"}


def test_rust_use_self_in_a_group_binds_the_prefix_name(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": "use crate::ledger::Ledger::{self, Kind};\n\nfn main() {}\n",
            "src/ledger.rs": "pub struct Ledger;\npub enum Kind {\n    A,\n}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/main.rs") == {"src/ledger.rs"}
    names = _rust_import_names(tmp_path, ["src/main.rs", "src/ledger.rs"])
    assert names["src/main.rs"] == {
        "Ledger": {"src/ledger.rs"},
        "Kind": {"src/ledger.rs"},
    }


def test_rust_use_self_alias_in_a_group_binds_the_alias(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": "use crate::ledger::Ledger::{self as L, Kind};\n\nfn main() {}\n",
            "src/ledger.rs": "pub struct Ledger;\npub enum Kind {\n    A,\n}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/main.rs") == {"src/ledger.rs"}
    names = _rust_import_names(tmp_path, ["src/main.rs", "src/ledger.rs"])
    assert names["src/main.rs"] == {
        "L": {"src/ledger.rs"},
        "Kind": {"src/ledger.rs"},
    }


def test_rust_self_super_walks_up_from_the_files_module_dir(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/a/b.rs": "use self::super::x;\n",
            "src/a/x.rs": "pub fn g() {}\n",
            "src/x.rs": "pub fn f() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/a/b.rs") == {"src/a/x.rs"}


def test_rust_inline_module_super_use_links_the_files_module_items(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/ledger.rs": "pub fn record_entry() {}\n\nmod tests {\n    use super::helper::f;\n}\n",
            "src/ledger/helper.rs": "pub fn f() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/ledger.rs") == {"src/ledger/helper.rs"}


def test_rust_nested_mod_declaration_in_an_inline_module_links_its_file(
    tmp_path: Path,
) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/ledger.rs": "pub fn record_entry() {}\n\nmod inner {\n    mod x;\n}\n",
            "src/ledger/inner/x.rs": "pub fn x() {}\n",
        },
    )
    assert _rust_import_targets(tmp_path, "src/ledger.rs") == {"src/ledger/inner/x.rs"}
