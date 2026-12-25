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


def _callees(scan, caller: str) -> set[str]:
    """The full set of callee symbol paths of one caller symbol. """
    return {c for caller_path, c in _calls(scan) if caller_path == caller}


def _write_files(root: Path, files: dict[str, str]) -> None:
    for rel_path, text in files.items():
        path = root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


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
    # `Foo.create()` with `import com.x.Foo` where the class lives in Foo.kt: the sibling
    # files' top-level `create` functions are not the method being called.
    (tmp_path / "build.gradle.kts").write_text("// gradle\n", encoding="utf-8")
    kt = tmp_path / "src" / "main" / "kotlin" / "com" / "x"
    kt.mkdir(parents=True)
    (kt / "Foo.kt").write_text(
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
    assert (caller, "src/main/kotlin/com/x/Foo.kt") in imports

    callees = {c for caller_sym, c in _calls(scan) if caller_sym == f"{caller}::Caller.run"}
    assert callees == set()


def test_java_qualified_call_never_picks_a_sibling_create_method(tmp_path: Path) -> None:
    # `Foo.create()` with `import com.x.Foo` where class Foo has no `create`: a same-named
    # method on another class in the import's files is not the target.
    (tmp_path / "pom.xml").write_text("<project></project>\n", encoding="utf-8")
    j = tmp_path / "src" / "main" / "java" / "com" / "x"
    j.mkdir(parents=True)
    (j / "Foo.java").write_text(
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
    assert (caller, "src/main/java/com/x/Foo.java") in imports
    callees = {c for caller_sym, c in _calls(scan) if caller_sym == f"{caller}::Caller.run"}
    assert callees == set()


# --- Scoped name bindings (#1523) ------------------------------------------------------------
# A bound name resolves only to the definition its own language scoping rules name. Where the
# name is explicitly bound and the target holds no such definition the answer is NO edge: never
# a file or a method that merely shares the name. Each case carries its unambiguous control.


def test_kotlin_import_alias_binds_only_the_alias(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "build.gradle.kts": "// gradle\n",
        "src/main/kotlin/a/A.kt": "package a\n\nfun helper(v: Int): Int = v\n",
        "src/main/kotlin/a/B.kt": "package a\n\nfun other(v: Int): Int = v\n",
        "src/main/kotlin/b/Use.kt": (
            "package b\n\nimport a.helper as aHelper\n\n"
            "fun helper(): Int = 0\n\n"
            "fun use(): Int = helper()\n\n"
            "fun useAlias(): Int = aHelper(1)\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="kt-import-alias")

    use = "src/main/kotlin/b/Use.kt"
    # `helper()` is the same file's own function: the alias bound aHelper, not helper.
    assert _callees(scan, f"{use}::use") == {f"{use}::helper"}
    # Control: the alias itself names a/helper.
    assert _callees(scan, f"{use}::useAlias") == {"src/main/kotlin/a/A.kt::helper"}


def test_kotlin_class_import_alias_does_not_hide_the_plain_import(tmp_path: Path) -> None:
    files = {
        "build.gradle.kts": "// gradle\n",
        "src/main/kotlin/a/Foo.kt": "package a\n\nclass Foo {\n    fun other(): Int = 1\n}\n",
        "src/main/kotlin/b/Foo.kt": "package b\n\nclass Foo {\n    fun create(): Int = 9\n}\n",
    }
    for idx, imports in enumerate((
        "import a.Foo as AFoo\nimport b.Foo\n",
        "import b.Foo\nimport a.Foo as AFoo\n",
    )):
        root = tmp_path / f"order{idx}"
        _write_files(root, {
            **files,
            "src/main/kotlin/c/Use.kt": (
                "package c\n\n" + imports
                + "\nclass Use {\n    fun run(): Int = Foo.create()\n}\n"
            ),
        })
        scan = ProjectScanner().scan(root, name=f"kt-class-alias-{idx}")
        assert _callees(scan, "src/main/kotlin/c/Use.kt::Use.run") == {
            "src/main/kotlin/b/Foo.kt::Foo.create"
        }


def test_go_parameter_type_resolves_through_its_package_binding(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "go.mod": "module example.com/demo\n\ngo 1.22\n",
        "store/a.go": "package store\n\ntype Store struct{}\n",
        "store/store.go": "package store\n\nfunc (s *Store) Get() int {\n    return 1\n}\n",
        "service/service.go": (
            "package service\n\n"
            'import "example.com/demo/store"\n\n'
            "func Run(store *store.Store) int {\n    return store.Get()\n}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="go-typed-parameter")

    assert _callees(scan, "service/service.go::Run") == {"store/store.go::Store.Get"}


def test_go_parameter_type_and_package_call_keep_their_own_targets(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "go.mod": "module example.com/demo\n\ngo 1.22\n",
        "config/config.go": (
            "package config\n\n"
            "type Config struct{}\n\n"
            "func (c *Config) Load() int {\n    return 1\n}\n\n"
            "func Load() int {\n    return 2\n}\n"
        ),
        "main.go": (
            "package main\n\n"
            'import "example.com/demo/config"\n\n'
            "func WithConfig(config *config.Config) int {\n    return config.Load()\n}\n\n"
            "func PackageLoad() int {\n    return config.Load()\n}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="go-config-shapes")

    assert _callees(scan, "main.go::WithConfig") == {"config/config.go::Config.Load"}
    assert _callees(scan, "main.go::PackageLoad") == {"config/config.go::Load"}


def test_go_bare_call_prefers_the_own_package_over_an_imported_one(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "go.mod": "module example.com/demo\n\ngo 1.22\n",
        "other/other.go": "package other\n\nfunc parse() int {\n    return 1\n}\n",
        "app/own.go": "package app\n\nfunc parse() int {\n    return 2\n}\n",
        "app/main.go": (
            "package app\n\n"
            'import "example.com/demo/other"\n\n'
            "func Run() int {\n    return parse()\n}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="go-own-package")

    assert _callees(scan, "app/main.go::Run") == {"app/own.go::parse"}


def test_kotlin_bare_call_prefers_the_same_package(tmp_path: Path) -> None:
    _write_files(tmp_path / "star", {
        "build.gradle.kts": "// gradle\n",
        "src/main/kotlin/a/A.kt": "package a\n\nfun helper(): Int = 1\n",
        "src/main/kotlin/p/Caller.kt": (
            "package p\n\nimport a.*\n\nfun helper(): Int = 2\n\nfun use(): Int = helper()\n"
        ),
    })
    star = ProjectScanner().scan(tmp_path / "star", name="kt-star-own-package")
    caller = "src/main/kotlin/p/Caller.kt"
    assert _callees(star, f"{caller}::use") == {f"{caller}::helper"}

    _write_files(tmp_path / "single", {
        "build.gradle.kts": "// gradle\n",
        "src/main/kotlin/a/A.kt": "package a\n\nclass Foo\n\nfun helper(): Int = 1\n",
        "src/main/kotlin/p/Caller.kt": (
            "package p\n\nimport a.Foo\n\nfun helper(): Int = 2\n\nfun use(): Int = helper()\n"
        ),
    })
    single = ProjectScanner().scan(tmp_path / "single", name="kt-single-own-package")
    assert _callees(single, f"{caller}::use") == {f"{caller}::helper"}

    # Control: the star import still reaches a/A.kt when the own package has no `helper`.
    _write_files(tmp_path / "star_control", {
        "build.gradle.kts": "// gradle\n",
        "src/main/kotlin/a/A.kt": "package a\n\nfun helper(): Int = 1\n",
        "src/main/kotlin/p/Caller.kt": "package p\n\nimport a.*\n\nfun use(): Int = helper()\n",
    })
    star_control = ProjectScanner().scan(tmp_path / "star_control", name="kt-star-control")
    assert _callees(star_control, f"{caller}::use") == {"src/main/kotlin/a/A.kt::helper"}


def test_ts_barrel_reexport_never_reaches_a_private_function(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "package.json": '{"name": "barrel"}\n',
        "src/other.ts": (
            "function helper(): number {\n  return 1;\n}\n\n"
            "export function otherHelper(): number {\n  return 2;\n}\n"
        ),
        "src/index.ts": 'export { helper } from "./other";\n',
        "src/use.ts": (
            'import { helper } from "./index";\n'
            'import { otherHelper } from "./other";\n\n'
            "export function run(): number {\n  return helper() + otherHelper();\n}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="ts-barrel")

    # `helper` is bound to index.ts, which re-exports it and defines nothing: no edge.
    assert _callees(scan, "src/use.ts::run") == {"src/other.ts::otherHelper"}


def test_ts_parameter_shadows_an_import_binding(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "package.json": '{"name": "shadow"}\n',
        "src/a.ts": (
            "function format(): string {\n  return \"\";\n}\n\n"
            "export class X {\n  value = 1;\n}\n"
        ),
        "src/use.ts": (
            'import { X } from "./a";\n\n'
            "export function go(format: unknown): unknown {\n  return format(X);\n}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="ts-param-shadow")

    # `format` is this function's parameter, not the private `format` of a.ts.
    assert _callees(scan, "src/use.ts::go") == set()


def test_ts_import_alias_names_the_original_definition(tmp_path: Path) -> None:
    _write_files(tmp_path / "clash", {
        "package.json": '{"name": "alias"}\n',
        "src/a.ts": (
            "export function run(): number {\n  return 1;\n}\n\n"
            "export function start(): number {\n  return 2;\n}\n"
        ),
        "src/use.ts": (
            'import { run as start } from "./a";\n\n'
            "export function go(): number {\n  return start();\n}\n"
        ),
    })
    clash = ProjectScanner().scan(tmp_path / "clash", name="ts-alias-clash")
    assert _callees(clash, "src/use.ts::go") == {"src/a.ts::run"}

    _write_files(tmp_path / "alone", {
        "package.json": '{"name": "alias-alone"}\n',
        "src/a.ts": "export function run(): number {\n  return 1;\n}\n",
        "src/use.ts": (
            'import { run as start } from "./a";\n\n'
            "export function go(): number {\n  return start();\n}\n"
        ),
    })
    alone = ProjectScanner().scan(tmp_path / "alone", name="ts-alias-alone")
    assert _callees(alone, "src/use.ts::go") == {"src/a.ts::run"}


def test_ts_named_namespace_and_require_bindings_keep_their_edges(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "package.json": '{"name": "bindings"}\n',
        "src/record.ts": "export function recordEntry(): number {\n  return 1;\n}\n",
        "src/named.ts": (
            'import { recordEntry } from "./record";\n\n'
            "export function go(): number {\n  return recordEntry();\n}\n"
        ),
        "src/namespaced.ts": (
            'import * as record from "./record";\n\n'
            "export function go(): number {\n  return record.recordEntry();\n}\n"
        ),
        "src/foo.js": (
            "function foo() {\n  return 1;\n}\n\n"
            "function f() {\n  return 2;\n}\n\n"
            "module.exports = { foo, f };\n"
        ),
        "src/destructured.js": (
            'const { foo, f: other } = require("./foo");\n\n'
            "function go() {\n  return foo() + other();\n}\n"
        ),
        "src/required.js": (
            'const foo = require("./foo");\n\n'
            "function go() {\n  return foo() + foo.f();\n}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="ts-binding-controls")

    assert _callees(scan, "src/named.ts::go") == {"src/record.ts::recordEntry"}
    assert _callees(scan, "src/namespaced.ts::go") == {"src/record.ts::recordEntry"}
    assert _callees(scan, "src/destructured.js::go") == {
        "src/foo.js::foo", "src/foo.js::f",
    }
    # The module is an object, so `foo()` calls nothing in it; only `foo.f()` does.
    assert _callees(scan, "src/required.js::go") == {"src/foo.js::f"}


def test_java_class_import_never_reaches_a_sibling_class(tmp_path: Path) -> None:
    _write_files(tmp_path / "case", {
        "pom.xml": "<project></project>\n",
        "src/main/java/com/x/Foo.java": (
            "package com.x;\n\n"
            "public class Foo extends Base {\n    public int other() { return 1; }\n}\n\n"
            "class FooHelper {\n    static int create() { return 10; }\n}\n"
        ),
        "src/main/java/com/x/Use.java": (
            "package com.y;\n\nimport com.x.Foo;\n\n"
            "public class Use {\n    public int run() { return Foo.create(); }\n}\n"
        ),
    })
    scan = ProjectScanner().scan(tmp_path / "case", name="java-single-file")

    assert _callees(scan, "src/main/java/com/x/Use.java::Use.run") == set()

    # Control: a static import of the same kind of member keeps its edge.
    _write_files(tmp_path / "control", {
        "pom.xml": "<project></project>\n",
        "src/main/java/com/x/RepositoryUtils.java": (
            "package com.x;\n\n"
            "public class RepositoryUtils {\n"
            "    public static boolean toContainsLike(String name) { return true; }\n"
            "}\n"
        ),
        "src/main/java/com/x/Use.java": (
            "package com.y;\n\nimport static com.x.RepositoryUtils.toContainsLike;\n\n"
            "public class Use {\n"
            "    public boolean run(String name) { return toContainsLike(name); }\n"
            "}\n"
        ),
    })
    control = ProjectScanner().scan(tmp_path / "control", name="java-static-control")

    assert _callees(control, "src/main/java/com/x/Use.java::Use.run") == {
        "src/main/java/com/x/RepositoryUtils.java::RepositoryUtils.toContainsLike"
    }


def test_kotlin_class_import_never_uses_a_top_level_function(tmp_path: Path) -> None:
    _write_files(tmp_path / "case", {
        "build.gradle.kts": "// gradle\n",
        "src/main/kotlin/a/Foo.kt": (
            "package a\n\nclass Foo {\n    fun other(): Int = 1\n}\n\nfun create(): Int = 10\n"
        ),
        "src/main/kotlin/b/Use.kt": (
            "package b\n\nimport a.Foo\n\n"
            "class Use {\n    fun run(): Int = Foo.create()\n}\n"
        ),
    })
    scan = ProjectScanner().scan(tmp_path / "case", name="kt-class-single-file")

    assert _callees(scan, "src/main/kotlin/b/Use.kt::Use.run") == set()

    # Control: a companion object's member is a method of Foo, so it resolves.
    _write_files(tmp_path / "control", {
        "build.gradle.kts": "// gradle\n",
        "src/main/kotlin/a/Foo.kt": (
            "package a\n\nclass Foo {\n    companion object {\n"
            "        fun create(): Int = 10\n    }\n}\n\nfun create(): Int = 20\n"
        ),
        "src/main/kotlin/b/Use.kt": (
            "package b\n\nimport a.Foo\n\n"
            "class Use {\n    fun run(): Int = Foo.create()\n}\n"
        ),
    })
    control = ProjectScanner().scan(tmp_path / "control", name="kt-companion-control")

    assert _callees(control, "src/main/kotlin/b/Use.kt::Use.run") == {
        "src/main/kotlin/a/Foo.kt::Foo.create"
    }


def test_go_package_variable_is_not_a_package_function(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "go.mod": "module example.com/demo\n\ngo 1.22\n",
        "store/store.go": (
            "package store\n\nvar Get = 1\n\ntype Store struct{}\n\n"
            "func (s *Store) Get() int {\n    return 2\n}\n"
        ),
        "main.go": (
            "package main\n\n"
            'import "example.com/demo/store"\n\n'
            "func Run() int {\n    return store.Get()\n}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="go-package-variable")

    # `store.Get()` names the package's Get, which is a variable, not Store.Get.
    assert _callees(scan, "main.go::Run") == set()


def test_c_static_function_of_a_companion_is_not_visible(tmp_path: Path) -> None:
    _write_files(tmp_path / "case", {
        "a.h": "int helper(void);\n",
        "a.c": '#include "a.h"\n\nstatic int helper(void) {\n    return 1;\n}\n',
        "util.h": "int helper(void);\n",
        "util.c": '#include "util.h"\n\nint helper(void) {\n    return 2;\n}\n',
        "m.c": '#include "a.h"\n#include "util.h"\n\nint run(void) {\n    return helper();\n}\n',
    })
    scan = ProjectScanner().scan(tmp_path / "case", name="c-static-companion")

    assert _callees(scan, "m.c::run") == {"util.c::helper"}

    # Control: without `static` the companion's definition is the one the includer reaches.
    _write_files(tmp_path / "control", {
        "a.h": "int helper(void);\n",
        "a.c": '#include "a.h"\n\nint helper(void) {\n    return 1;\n}\n',
        "m.c": '#include "a.h"\n\nint run(void) {\n    return helper();\n}\n',
    })
    control = ProjectScanner().scan(tmp_path / "control", name="c-companion-control")

    assert _callees(control, "m.c::run") == {"a.c::helper"}


def test_ts_member_chain_never_uses_an_imported_module_by_its_last_segment(
    tmp_path: Path,
) -> None:
    _write_files(tmp_path, {
        "package.json": '{"name": "member-chain"}\n',
        "src/store.ts": "export function get(): number {\n  return 1;\n}\n",
        "src/registry.ts": "export class Registry {\n  get(): number {\n    return 2;\n  }\n}\n",
        "src/own.ts": (
            'import { store } from "./store";\n'
            'import { Registry } from "./registry";\n\n'
            "export class Own {\n"
            "  store: Registry;\n\n"
            "  run(): number {\n    return this.store.get();\n  }\n"
            "}\n"
        ),
        "src/loose.ts": (
            'import { store } from "./store";\n\n'
            "export class Loose {\n"
            "  run(x: unknown): number {\n    return x.store.get();\n  }\n"
            "}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="ts-member-chain")

    # `this.store` is the field, typed Registry: never the imported `store` module's `get`.
    assert _callees(scan, "src/own.ts::Own.run") == {"src/registry.ts::Registry.get"}
    # `x.store` has no declared type: still no edge to the imported module's `get`.
    assert _callees(scan, "src/loose.ts::Loose.run") == set()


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
    from menhir.infrastructure.polyglot_treesitter import JsModules, extract_polyglot_imports
    from menhir.infrastructure.project_scanner import FileEntry

    _, file_imports = extract_polyglot_imports(
        tmp_path, [FileEntry(p) for p in rel_paths], lambda p: p.read_text(encoding="utf-8"),
        JsModules(tmp_path, rel_paths, Path.read_text),
    )
    # Rust's name binding is still `local name -> target files`; project the new model onto it.
    return {
        path: {
            local: {target.file for target in targets}
            for local, targets in bound.names.get((), {}).items()
        }
        for path, bound in file_imports.items()
    }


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


def test_rust_use_self_in_a_group_links_and_binds_the_module(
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
    assert names["src/main.rs"] == {
        "ledger": {"src/ledger.rs"},
        "record_entry": {"src/ledger.rs"},
    }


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


def test_rust_inline_module_use_scopes_bare_calls(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": (
                "use crate::real::run;\n"
                "fn go() { run(); }\n"
                "#[cfg(test)]\n"
                "mod tests {\n"
                "    use crate::mock::run;\n"
                "    fn t() { run(); }\n"
                "}\n"
            ),
            "src/real.rs": "pub fn run() {}\n",
            "src/mock.rs": "pub fn run() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-inline-use")

    targets = {e.target_path for e in scan.imports if e.source_path == "src/main.rs"}
    assert targets == {"src/real.rs", "src/mock.rs"}
    assert _callees(scan, "src/main.rs::go") == {"src/real.rs::run"}
    assert _callees(scan, "src/main.rs::t") == {"src/mock.rs::run"}


def test_rust_inline_module_use_scopes_type_calls(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": (
                "use crate::real::Store;\n"
                "fn go() { Store::open(); }\n"
                "mod tests {\n"
                "    use crate::mock::Store;\n"
                "    fn t() { Store::open(); }\n"
                "}\n"
            ),
            "src/real.rs": "pub struct Store;\nimpl Store {\n    pub fn open() {}\n}\n",
            "src/mock.rs": "pub struct Store;\nimpl Store {\n    pub fn open() {}\n}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-inline-use-type")

    assert _callees(scan, "src/main.rs::go") == {"src/real.rs::Store.open"}
    assert _callees(scan, "src/main.rs::t") == {"src/mock.rs::Store.open"}


def test_rust_function_local_uses_have_their_own_scopes(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": (
                "fn a() {\n"
                "    use crate::real::run;\n"
                "    run();\n"
                "}\n"
                "fn b() {\n"
                "    use crate::mock::run;\n"
                "    run();\n"
                "}\n"
            ),
            "src/real.rs": "pub fn run() {}\n",
            "src/mock.rs": "pub fn run() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-local-use")

    targets = {e.target_path for e in scan.imports if e.source_path == "src/main.rs"}
    assert targets == {"src/real.rs", "src/mock.rs"}
    assert _callees(scan, "src/main.rs::a") == {"src/real.rs::run"}
    assert _callees(scan, "src/main.rs::b") == {"src/mock.rs::run"}


def test_rust_build_rs_is_a_normal_module_without_cargo_toml_beside_it(
    tmp_path: Path,
) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/build.rs": "use super::config::X;\nmod steps;\nfn build() { X(); }\n",
            "src/config.rs": "pub fn X() {}\n",
            "src/build/steps.rs": "pub fn step() {}\n",
            "src/cmd/build.rs": "use super::common::X;\nfn build_cmd() { X(); }\n",
            "src/cmd/common.rs": "pub fn X() {}\n",
            "src/common.rs": "pub fn X() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-build-module")

    build_targets = {e.target_path for e in scan.imports if e.source_path == "src/build.rs"}
    cmd_targets = {
        e.target_path for e in scan.imports if e.source_path == "src/cmd/build.rs"
    }
    # The repository walk skips any directory named `build`, so `src/build/steps.rs` is
    # not in this end-to-end file set; the explicit file set below covers its path rule.
    assert build_targets == {"src/config.rs"}
    assert cmd_targets == {"src/cmd/common.rs"}
    assert _callees(scan, "src/build.rs::build") == {"src/config.rs::X"}
    assert _callees(scan, "src/cmd/build.rs::build_cmd") == {"src/cmd/common.rs::X"}

    from menhir.infrastructure.polyglot_treesitter import JsModules, extract_polyglot_imports
    from menhir.infrastructure.project_scanner import FileEntry

    edges, _ = extract_polyglot_imports(
        tmp_path,
        [FileEntry("src/build.rs"), FileEntry("src/build/steps.rs")],
        lambda path: path.read_text(encoding="utf-8"),
        JsModules(tmp_path, (), Path.read_text),
    )
    assert {e.target_path for e in edges if e.source_path == "src/build.rs"} == {
        "src/build/steps.rs"
    }


def test_rust_build_rs_beside_cargo_toml_or_at_root_is_a_crate_root(
    tmp_path: Path,
) -> None:
    _crate = tmp_path / "beside"
    _write_files(
        _crate,
        {
            "app/Cargo.toml": '[package]\nname = "app"\nversion = "0.1.0"\n',
            "app/build.rs": (
                "mod steps;\n"
                "use crate::config::X;\n"
                "use super::other::Y;\n"
                "fn build() { X(); }\n"
            ),
            "app/steps.rs": "pub fn step() {}\n",
            "app/config.rs": "pub fn X() {}\n",
            "app/other.rs": "pub fn Y() {}\n",
        },
    )
    scan = ProjectScanner().scan(_crate, name="rust-build-root")

    targets = {
        e.target_path for e in scan.imports if e.source_path == "app/build.rs"
    }
    assert targets == {"app/steps.rs", "app/config.rs"}
    assert _callees(scan, "app/build.rs::build") == {"app/config.rs::X"}

    _root = tmp_path / "atroot"
    _write_files(
        _root,
        {
            "Cargo.toml": '[package]\nname = "root"\nversion = "0.1.0"\n',
            "build.rs": "mod steps;\nfn main() {}\n",
            "steps.rs": "pub fn step() {}\n",
        },
    )
    root_scan = ProjectScanner().scan(_root, name="rust-build-at-root")
    assert {
        e.target_path for e in root_scan.imports if e.source_path == "build.rs"
    } == {"steps.rs"}


def test_rust_super_use_resolves_the_parent_module_file_or_mod_rs(
    tmp_path: Path,
) -> None:
    flat = tmp_path / "flat"
    _write_files(
        flat,
        {
            "Cargo.toml": '[package]\nname = "flat"\nversion = "0.1.0"\n',
            "src/a.rs": "pub fn f() {}\npub struct Foo;\n",
            "src/a/b.rs": (
                "use super::{self, Foo};\n"
                "use super::f;\n"
                "fn g() { f(); }\n"
            ),
            "src/a/c.rs": "use super::*;\nfn h() { f(); }\n",
        },
    )
    flat_scan = ProjectScanner().scan(flat, name="rust-super-flat")
    assert {
        e.target_path for e in flat_scan.imports if e.source_path == "src/a/b.rs"
    } == {"src/a.rs"}
    assert _callees(flat_scan, "src/a/b.rs::g") == {"src/a.rs::f"}
    assert {
        e.target_path for e in flat_scan.imports if e.source_path == "src/a/c.rs"
    } == {"src/a.rs"}
    assert _callees(flat_scan, "src/a/c.rs::h") == {"src/a.rs::f"}

    mod_dir = tmp_path / "moddir"
    _write_files(
        mod_dir,
        {
            "Cargo.toml": '[package]\nname = "moddir"\nversion = "0.1.0"\n',
            "src/a/mod.rs": "pub fn f() {}\npub struct Foo;\n",
            "src/a/b.rs": (
                "use super::{self, Foo};\n"
                "use super::f;\n"
                "fn g() { f(); }\n"
            ),
            "src/a/c.rs": "use super::*;\nfn h() { f(); }\n",
        },
    )
    mod_scan = ProjectScanner().scan(mod_dir, name="rust-super-mod")
    assert {
        e.target_path for e in mod_scan.imports if e.source_path == "src/a/b.rs"
    } == {"src/a/mod.rs"}
    assert _callees(mod_scan, "src/a/b.rs::g") == {"src/a/mod.rs::f"}
    assert {
        e.target_path for e in mod_scan.imports if e.source_path == "src/a/c.rs"
    } == {"src/a/mod.rs"}
    assert _callees(mod_scan, "src/a/c.rs::h") == {"src/a/mod.rs::f"}


def test_rust_use_alias_binds_the_original_definition_not_a_same_name(
    tmp_path: Path,
) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": (
                "use crate::ledger::record as rec;\n"
                "use crate::other;\n"
                "fn go() { rec(); }\n"
                "fn control() {\n"
                "    use crate::ledger::rec;\n"
                "    rec();\n"
                "}\n"
            ),
            "src/ledger.rs": "pub fn record() {}\npub fn rec() {}\n",
            "src/other.rs": "pub fn rec() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-alias")

    assert _callees(scan, "src/main.rs::go") == {"src/ledger.rs::record"}
    assert _callees(scan, "src/main.rs::control") == {"src/ledger.rs::rec"}


def test_rust_type_path_method_never_uses_a_free_function(
    tmp_path: Path,
) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": (
                "use crate::ledger::Ledger;\n"
                "use crate::config::Config;\n"
                "use crate::free;\n"
                "fn d() { Ledger::default(); }\n"
                "fn n() { Ledger::new(); }\n"
                "fn c() { Config::default(); }\n"
            ),
            "src/ledger.rs": (
                "pub struct Ledger;\n"
                "impl Ledger {\n"
                "    pub fn new() {}\n"
                "}\n"
                "pub fn new() {}\n"
            ),
            "src/config.rs": (
                "pub struct Config;\n"
                "impl Config {\n"
                "    pub fn default() {}\n"
                "}\n"
            ),
            "src/free.rs": "pub fn new() {}\npub fn default() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-type-method")

    assert _callees(scan, "src/main.rs::d") == set()
    assert _callees(scan, "src/main.rs::n") == {"src/ledger.rs::Ledger.new"}
    assert _callees(scan, "src/main.rs::c") == {"src/config.rs::Config.default"}


def test_rust_pub_use_reexport_never_falls_through_to_another_file(
    tmp_path: Path,
) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": (
                "use crate::api::run;\n"
                "use crate::other;\n"
                "fn go() { run(); }\n"
            ),
            "src/api.rs": "pub use crate::real::run;\n",
            "src/real.rs": "pub fn run() {}\n",
            "src/other.rs": "pub fn run() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-reexport")

    assert {
        e.target_path for e in scan.imports if e.source_path == "src/main.rs"
    } == {"src/api.rs", "src/other.rs"}
    assert _callees(scan, "src/main.rs::go") == set()

    control = tmp_path / "control"
    _write_files(
        control,
        {
            "Cargo.toml": '[package]\nname = "control"\nversion = "0.1.0"\n',
            "src/main.rs": (
                "use crate::api::run;\n"
                "use crate::other;\n"
                "fn go() { run(); }\n"
            ),
            "src/api.rs": "pub fn run() {}\n",
            "src/other.rs": "pub fn run() {}\n",
        },
    )
    control_scan = ProjectScanner().scan(control, name="rust-reexport-control")
    assert _callees(control_scan, "src/main.rs::go") == {"src/api.rs::run"}


def test_rust_raw_identifiers_and_visibility_use_bind_and_call(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": (
                "mod r#type;\n"
                "use crate::r#type::Kind;\n"
                "pub (crate) use crate::a::X;\n"
                "pub(in crate::b) use crate::b::Y;\n"
                "fn go() { Kind::open(); X(); Y(); }\n"
            ),
            "src/type.rs": "pub struct Kind;\nimpl Kind {\n    pub fn open() {}\n}\n",
            "src/a.rs": "pub fn X() {}\n",
            "src/b.rs": "pub fn Y() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-raw-ident")

    assert {
        e.target_path for e in scan.imports if e.source_path == "src/main.rs"
    } == {"src/type.rs", "src/a.rs", "src/b.rs"}
    assert _callees(scan, "src/main.rs::go") == {
        "src/type.rs::Kind.open",
        "src/a.rs::X",
        "src/b.rs::Y",
    }


def test_rust_full_path_call_ignores_a_last_segment_import_binding(
    tmp_path: Path,
) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": (
                "use crate::b::store;\n"
                "fn go() { crate::a::store::open(); }\n"
                "fn control() { store::open(); }\n"
            ),
            "src/a/store.rs": "pub fn open() {}\n",
            "src/b/store.rs": "pub fn open() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-full-path")

    assert {
        e.target_path for e in scan.imports if e.source_path == "src/main.rs"
    } == {"src/b/store.rs"}
    assert _callees(scan, "src/main.rs::go") == {"src/a/store.rs::open"}
    assert _callees(scan, "src/main.rs::control") == {"src/b/store.rs::open"}


def test_rust_inline_module_super_glob_sees_parent_fn_and_import(
    tmp_path: Path,
) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/ledger.rs": (
                "use crate::store::Store;\n"
                "pub fn helper() {}\n"
                "mod tests {\n"
                "    use super::*;\n"
                "    fn t() {\n"
                "        helper();\n"
                "        Store::open();\n"
                "    }\n"
                "}\n"
                "mod control {\n"
                "    fn c() { Store::open(); }\n"
                "}\n"
            ),
            "src/store.rs": "pub struct Store;\nimpl Store {\n    pub fn open() {}\n}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-super-glob")

    assert {
        e.target_path for e in scan.imports if e.source_path == "src/ledger.rs"
    } == {"src/store.rs"}
    assert _callees(scan, "src/ledger.rs::t") == {
        "src/ledger.rs::helper",
        "src/store.rs::Store.open",
    }
    assert _callees(scan, "src/ledger.rs::c") == set()


def test_rust_glob_over_an_enums_items_opens_nothing(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": "use crate::ledger::Kind::*;\nfn go() { open(); }\n",
            "src/ledger.rs": "pub enum Kind {\n    A,\n}\npub fn open() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-kind-glob")

    assert {
        e.source_path for e in scan.imports
    } == set()
    assert _callees(scan, "src/main.rs::go") == set()

    control = tmp_path / "control"
    _write_files(
        control,
        {
            "Cargo.toml": '[package]\nname = "control"\nversion = "0.1.0"\n',
            "src/main.rs": "use crate::ledger::*;\nfn go() { open(); }\n",
            "src/ledger.rs": "pub fn open() {}\n",
        },
    )
    control_scan = ProjectScanner().scan(control, name="rust-module-glob")
    assert {
        (e.source_path, e.target_path) for e in control_scan.imports
    } == {("src/main.rs", "src/ledger.rs")}
    assert _callees(control_scan, "src/main.rs::go") == {"src/ledger.rs::open"}


def test_rust_plain_module_call_and_same_file_fallback(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": (
                "mod ledger;\n"
                "fn helper() {}\n"
                "fn go() {\n"
                "    ledger::run();\n"
                "    helper();\n"
                "}\n"
            ),
            "src/ledger.rs": "pub fn run() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-module-call")

    assert {
        e.target_path for e in scan.imports if e.source_path == "src/main.rs"
    } == {"src/ledger.rs"}
    assert _callees(scan, "src/main.rs::go") == {
        "src/ledger.rs::run",
        "src/main.rs::helper",
    }


def test_rust_inline_super_binds_parent_imports_and_definitions_with_as(
    tmp_path: Path,
) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/ledger.rs": (
                "use crate::store::Store;\n"
                "pub fn helper() {}\n"
                "mod tests {\n"
                "    use super::Store as S;\n"
                "    use super::helper as h;\n"
                "    fn t() { S::open(); h(); }\n"
                "}\n"
            ),
            "src/store.rs": "pub struct Store;\nimpl Store {\n    pub fn open() {}\n}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-inline-super-parent")

    assert _callees(scan, "src/ledger.rs::t") == {
        "src/store.rs::Store.open",
        "src/ledger.rs::helper",
    }


def test_rust_self_and_self_type_receivers_and_declared_receiver_type(
    tmp_path: Path,
) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": (
                "use crate::store::Store as S;\n"
                "struct Own;\n"
                "impl Own {\n"
                "    fn selfcall(&self) { self.helper(); Self::other(); }\n"
                "    fn helper(&self) {}\n"
                "    fn other() {}\n"
                "}\n"
                "fn recv(s: S) { s.open(); }\n"
            ),
            "src/store.rs": (
                "pub struct Store;\n"
                "impl Store {\n    pub fn open() {}\n}\n"
                "pub struct Own;\n"
                "impl Own {\n    pub fn helper(&self) {}\n}\n"
            ),
            "src/shadow.rs": (
                "use crate::real::run;\n"
                "fn shadow(run: i32) { run(); }\n"
            ),
            "src/real.rs": "pub fn run() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-receivers")

    assert _callees(scan, "src/main.rs::Own.selfcall") == {
        "src/main.rs::Own.helper",
        "src/main.rs::Own.other",
    }
    assert _callees(scan, "src/main.rs::recv") == {"src/store.rs::Store.open"}
    assert _callees(scan, "src/shadow.rs::shadow") == set()


def test_rust_full_paths_self_super_and_module_type_method(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/main.rs": (
                "mod a;\n"
                "fn f() {}\n"
                "fn g() { self::f(); }\n"
                "fn h() { a::Type::f(); }\n"
            ),
            "src/a.rs": (
                "pub struct Type;\n"
                "impl Type {\n    pub fn f() {}\n}\n"
                "fn af() { super::f(); }\n"
            ),
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-full-paths")

    assert _callees(scan, "src/main.rs::g") == {"src/main.rs::f"}
    assert _callees(scan, "src/main.rs::h") == {"src/a.rs::Type.f"}
    assert _callees(scan, "src/a.rs::af") == {"src/main.rs::f"}


def test_java_parameter_does_not_shadow_a_bare_method_call(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "pom.xml": "<project></project>\n",
        "src/main/java/demo/Company.java": (
            "package demo;\n\n"
            "public class Company {\n"
            "    String company(String v) { return v; }\n"
            "    void explore(String company) { company(company); }\n"
            "}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="java-param-method")

    caller = "src/main/java/demo/Company.java::Company.explore"
    assert _callees(scan, caller) == {"src/main/java/demo/Company.java::Company.company"}


def test_kotlin_non_invokable_parameter_does_not_shadow_a_bare_call(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "build.gradle.kts": "// gradle\n",
        "src/main/kotlin/demo/Use.kt": (
            "package demo\n\n"
            "private fun source(id: Int) {}\n\n"
            "fun set(source: Int) { source(source) }\n\n"
            "fun format(n: Int): Int = n\n\n"
            "fun go(format: (Int) -> Unit) { format(1) }\n\n"
            "fun lam() { listOf(1).forEach { format -> format(1) } }\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="kotlin-param-shadow")
    use = "src/main/kotlin/demo/Use.kt"

    assert _callees(scan, f"{use}::set") == {f"{use}::source"}
    assert _callees(scan, f"{use}::go") == set()
    assert _callees(scan, f"{use}::lam") == set()


# --- Rust 2018 uniform paths ------------------------------------------------------------


def test_rust_uniform_path_use_binds_a_child_module(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/lib.rs": "mod ledger;\nuse ledger::record;\npub fn f() { record(); }\n",
            "src/ledger.rs": "pub fn record() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-uniform-use")

    assert {
        e.target_path for e in scan.imports if e.source_path == "src/lib.rs"
    } == {"src/ledger.rs"}
    assert _callees(scan, "src/lib.rs::f") == {"src/ledger.rs::record"}


def test_rust_uniform_path_grouped_use_binds_a_child_module(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/lib.rs": "mod ledger;\nuse ledger::{record};\npub fn f() { record(); }\n",
            "src/ledger.rs": "pub fn record() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-uniform-group")

    assert {
        e.target_path for e in scan.imports if e.source_path == "src/lib.rs"
    } == {"src/ledger.rs"}
    assert _callees(scan, "src/lib.rs::f") == {"src/ledger.rs::record"}


def test_rust_uniform_path_pub_use_binds_a_child_module(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/lib.rs": "mod ledger;\npub use ledger::record;\npub fn f() { record(); }\n",
            "src/ledger.rs": "pub fn record() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-uniform-pub-use")

    assert {
        e.target_path for e in scan.imports if e.source_path == "src/lib.rs"
    } == {"src/ledger.rs"}
    assert _callees(scan, "src/lib.rs::f") == {"src/ledger.rs::record"}


def test_rust_uniform_path_type_use_binds_a_child_module_type(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/lib.rs": "mod ledger;\nuse ledger::Ledger;\npub fn f() { Ledger::new(); }\n",
            "src/ledger.rs": (
                "pub struct Ledger;\n"
                "impl Ledger {\n"
                "    pub fn new() -> Self { Ledger }\n"
                "}\n"
            ),
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-uniform-type")

    assert {
        e.target_path for e in scan.imports if e.source_path == "src/lib.rs"
    } == {"src/ledger.rs"}
    assert _callees(scan, "src/lib.rs::f") == {"src/ledger.rs::Ledger.new"}


def test_rust_uniform_path_use_in_an_integration_test(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "tests/it.rs": "mod common;\nuse common::{helper};\nfn t() { helper(); }\n",
            "tests/common/mod.rs": "pub fn helper() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-uniform-integration")

    assert {
        e.target_path for e in scan.imports if e.source_path == "tests/it.rs"
    } == {"tests/common/mod.rs"}
    assert _callees(scan, "tests/it.rs::t") == {"tests/common/mod.rs::helper"}


def test_rust_uniform_path_use_in_a_submodule_mod_rs(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/a/mod.rs": (
                "mod formatter;\nuse formatter::Csv;\nfn build() { Csv::new(); }\n"
            ),
            "src/a/formatter.rs": (
                "pub struct Csv;\n"
                "impl Csv {\n"
                "    pub fn new() -> Self { Csv }\n"
                "}\n"
            ),
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-uniform-submodule")

    assert {
        e.target_path for e in scan.imports if e.source_path == "src/a/mod.rs"
    } == {"src/a/formatter.rs"}
    assert _callees(scan, "src/a/mod.rs::build") == {"src/a/formatter.rs::Csv.new"}


def test_rust_uniform_path_unknown_first_segment_stays_external(tmp_path: Path) -> None:
    _rust_repo(
        tmp_path,
        {
            "src/lib.rs": "use serde::record;\npub fn f() { record(); }\n",
            "src/serde.rs": "pub fn record() {}\n",
        },
    )
    scan = ProjectScanner().scan(tmp_path, name="rust-uniform-control")

    assert {
        e.target_path for e in scan.imports if e.source_path == "src/lib.rs"
    } == set()
    assert _callees(scan, "src/lib.rs::f") == set()


# Each test below pins a constructor parameter that also declares a field: its declared type is
# visible inside its own class/record declaration only (where it wins over a file-wide type),
# while a plain constructor parameter stays inside the constructor.


def test_ts_constructor_parameter_property_counts_as_a_field(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "package.json": '{"name": "param-property"}\n',
        "src/chat.ts": (
            "export class HeadroomClient {\n"
            "  rawFetch() {}\n"
            "}\n"
            "class ChatCompletions {\n"
            "  constructor(private client: HeadroomClient) {}\n"
            "  create() { this.client.rawFetch(); }\n"
            "}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="ts-param-property")

    assert _callees(scan, "src/chat.ts::ChatCompletions.create") == {
        "src/chat.ts::HeadroomClient.rawFetch"
    }


def test_kotlin_primary_constructor_property_counts_as_a_field(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "build.gradle.kts": "// gradle\n",
        "src/main/kotlin/demo/Use.kt": (
            "package demo\n\n"
            "class Client {\n"
            "    fun fetch() {}\n"
            "}\n\n"
            "class A(private val client: Client) {\n"
            "    fun go() { client.fetch() }\n"
            "}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="kt-ctor-property")

    assert _callees(scan, "src/main/kotlin/demo/Use.kt::A.go") == {
        "src/main/kotlin/demo/Use.kt::Client.fetch"
    }


def test_java_record_component_counts_as_a_field(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "pom.xml": "<project></project>\n",
        "src/main/java/demo/R.java": (
            "package demo;\n\n"
            "class Client {\n"
            "    void fetch() {}\n"
            "}\n\n"
            "record R(Client client) {\n"
            "    void go() { client.fetch(); }\n"
            "}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="java-record-component")

    assert _callees(scan, "src/main/java/demo/R.java::R.go") == {
        "src/main/java/demo/R.java::Client.fetch"
    }


def test_java_record_component_never_overwrites_another_class_field(tmp_path: Path) -> None:
    # `posts` in `Service.list()` is Service's field: the record's component of the same name
    # is visible only inside the record, never file-wide.
    _write_files(tmp_path, {
        "pom.xml": "<project></project>\n",
        "src/main/java/demo/Repo.java": (
            "package demo;\n\n"
            "public class Repo {\n"
            "    public void source() {}\n"
            "}\n"
        ),
        "src/main/java/demo/Service.java": (
            "package demo;\n\n"
            "import demo.Repo;\n\n"
            "public class Service {\n"
            "    private final Repo posts;\n\n"
            "    void list() {\n"
            "        posts.source();\n"
            "    }\n\n"
            "    public record Request(java.util.List<String> posts) {}\n"
            "}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="java-record-component-scope")

    assert _callees(scan, "src/main/java/demo/Service.java::Service.list") == {
        "src/main/java/demo/Repo.java::Repo.source"
    }


def test_ts_constructor_parameter_property_scopes_to_its_own_class(tmp_path: Path) -> None:
    # `Service.posts` is a file-wide field; `Wrapper`'s constructor property is Wrapper's own
    # and wins there, so each `this.posts.source()` reaches its own declared type.
    _write_files(tmp_path, {
        "package.json": '{"name": "param-property-scope"}\n',
        "src/chat.ts": (
            "export class Repo {\n"
            "  source() {}\n"
            "}\n"
            "export class Other {\n"
            "  source() {}\n"
            "}\n"
            "class Service {\n"
            "  private posts: Repo;\n"
            "  use() { this.posts.source(); }\n"
            "}\n"
            "class Wrapper {\n"
            "  constructor(private posts: Other) {}\n"
            "  run() { this.posts.source(); }\n"
            "}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="ts-param-property-scope")

    assert _callees(scan, "src/chat.ts::Service.use") == {"src/chat.ts::Repo.source"}
    assert _callees(scan, "src/chat.ts::Wrapper.run") == {"src/chat.ts::Other.source"}


_JAVA_USE = "src/main/java/b/Use.java"
_KT_USE = "src/main/kotlin/b/Use.kt"


@pytest.mark.parametrize(
    ("files", "caller", "expected"),
    [
        pytest.param(
            {
                "package.json": '{"name": "ext"}\n',
                "src/client.ts": (
                    "export class Client { get() {} }\nexport class Other { go() {} }\n"
                ),
                "src/use.ts": (
                    "import { Client } from 'pkg';\nimport { Other } from './client';\n"
                    "export function f(c: Client, o: Other) { c.get(); Client.get(); o.go(); }\n"
                ),
            },
            "src/use.ts::f",
            {"src/client.ts::Other.go"},
            id="ts",
        ),
        pytest.param(
            {
                "pom.xml": "<project/>\n",
                "src/main/java/a/Service.java": (
                    "package a;\npublic class Service { public void go() {} }\n"
                    "class Config { static void load() {} void read() {} }\n"
                ),
                _JAVA_USE: (
                    "package b;\nimport ext.lib.Config;\nimport a.Service;\n"
                    "public class Use {\n"
                    "  void f(Config c, Service s) { c.read(); Config.load(); s.go(); }\n}\n"
                ),
            },
            f"{_JAVA_USE}::Use.f",
            {"src/main/java/a/Service.java::Service.go"},
            id="java",
        ),
        pytest.param(
            {
                "build.gradle.kts": "",
                "src/main/kotlin/b/Run.kt": "package b\nfun run() {}\nfun other() {}\n",
                _KT_USE: "package b\nimport ext.lib.run\nfun f() { run(); other() }\n",
            },
            f"{_KT_USE}::f",
            {"src/main/kotlin/b/Run.kt::other"},
            id="kotlin",
        ),
        pytest.param(
            {
                "go.mod": "module ex.com/d\n",
                "store/store.go": (
                    "package store\n\ntype Client struct{}\n\nfunc (c *Client) Get() {}\n"
                    "\nfunc Open() {}\n"
                ),
                "svc/svc.go": (
                    'package svc\n\nimport (\n\t"ex.com/d/store"\n\t"github.com/x/redis"\n)\n\n'
                    "func F(c *redis.Client) {\n\tc.Get()\n\tstore.Open()\n}\n"
                ),
            },
            "svc/svc.go::F",
            {"store/store.go::Open"},
            id="go",
        ),
        pytest.param(
            {
                "Cargo.toml": '[package]\nname = "d"\n',
                "src/lib.rs": "mod a;\nmod u;\n",
                "src/a.rs": (
                    "pub fn run() {}\npub fn other() {}\npub struct Config;\n"
                    "impl Config { pub fn load() {} }\n"
                ),
                "src/u.rs": (
                    "use ext::{run, Config};\nuse crate::a::*;\n"
                    "fn f() { run(); Config::load(); other(); }\n"
                ),
            },
            "src/u.rs::f",
            {"src/a.rs::other"},
            id="rust",
        ),
    ],
)
def test_an_externally_imported_name_never_reaches_a_local_namesake(
    tmp_path: Path, files: dict[str, str], caller: str, expected: set[str]
) -> None:
    _write_files(tmp_path, files)

    assert _callees(ProjectScanner().scan(tmp_path, name="external-name"), caller) == expected


def test_rust_module_import_does_not_hide_a_same_named_function(tmp_path: Path) -> None:
    # Modules and functions are separate namespaces, so `process()` can only be the local fn.
    _write_files(tmp_path, {
        "Cargo.toml": '[package]\nname = "d"\n',
        "src/main.rs": "use std::process;\nfn process() {}\nfn main() { process(); }\n",
    })

    scan = ProjectScanner().scan(tmp_path, name="rust-module-and-fn")

    assert _callees(scan, "src/main.rs::main") == {"src/main.rs::process"}


def test_go_import_binds_the_declared_package_name(tmp_path: Path) -> None:
    _write_files(tmp_path, {
        "go.mod": "module ex.com/d\n",
        "go-store/store.go": (
            "package store\n\ntype Store struct{}\n\nfunc (s *Store) Get() {}\n\nfunc Open() {}\n"
        ),
        "svc/svc.go": (
            'package svc\n\nimport "ex.com/d/go-store"\n\n'
            "func F(s *store.Store) {\n\ts.Get()\n\tstore.Open()\n}\n"
        ),
    })

    scan = ProjectScanner().scan(tmp_path, name="go-declared-package")

    assert _callees(scan, "svc/svc.go::F") == {
        "go-store/store.go::Store.Get", "go-store/store.go::Open",
    }
