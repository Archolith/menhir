"""Polyglot import extraction.

Part of menhir.infrastructure.polyglot_treesitter; re-exported by that facade.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Collection, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from menhir.infrastructure.project_scanner_core import FileEntry, ImportEdge
from menhir.infrastructure.polyglot_treesitter_bindings import (
    FileImports, ImportTarget,
)
from menhir.infrastructure.polyglot_treesitter_fields import class_field_table
from menhir.infrastructure.polyglot_treesitter_c_linkage import record_c_functions
from menhir.infrastructure.polyglot_treesitter_core import (
    _TS_JS_LANGS, _JVM_LANGS, _C_CPP_LANGS, is_treesitter_available, lang_for_path, _parse_tree, _node_text, _child_text_by_field, _first_child_of_types,
    _walk_nodes,
)
from menhir.infrastructure.polyglot_treesitter_js import JsModules, JsRead, read_js_module
from menhir.infrastructure.polyglot_treesitter_rust import bind_rust_imports
from menhir.infrastructure.polyglot_treesitter_symbols import _read_go_module_path
from menhir.infrastructure.scan_memory import ScanMemory, digest

if TYPE_CHECKING:
    from tree_sitter import Node, Tree




def _extract_jvm_imports(tree: Node, data: bytes) -> tuple[str, list[tuple[str, str]]]:
    """Return `(package, [(import path, alias)])`; the alias of an `import ... as g` is `g`."""
    package = ""
    imports: list[tuple[str, str]] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type in ("package_header", "package_declaration"):
            m = re.search(r"package\s+([A-Za-z0-9_.]+)", _node_text(node, data))
            if m:
                package = m.group(1)
            continue
        if node.type in ("import_header", "import_declaration"):
            m = _JVM_IMPORT.search(_node_text(node, data))
            if m:
                imports.append((m.group(1), m.group(2) or ""))
            continue
        stack.extend(node.children)
    return package, imports


_JVM_IMPORT = re.compile(
    r"import\s+(?:static\s+)?([A-Za-z0-9_.*]+)(?:\s+as\s+([A-Za-z_][A-Za-z0-9_]*))?"
)


def _extract_jvm_package_and_imports(
    tree: Any, data: bytes, lang: str
) -> tuple[str, list[str]]:
    package, imports = _extract_jvm_imports(tree, data)
    return package, [path for path, _alias in imports]


_JAVA_TYPE_NODES = frozenset({
    "class_declaration", "interface_declaration", "enum_declaration",
    "record_declaration", "annotation_type_declaration",
})
_KOTLIN_TYPE_NODES = frozenset({"class_declaration", "object_declaration"})


def _jvm_top_level_types(root: Node, data: bytes, lang: str) -> set[str]:
    """The type names a Java or Kotlin file declares directly under the file root.

    Nested types are not included: only the root's children are read.
    """
    if lang == "java":
        names = (
            _child_text_by_field(node, "name", data)
            for node in root.children
            if node.type in _JAVA_TYPE_NODES
        )
    else:
        names = (
            _kotlin_type_name(node, data)
            for node in root.children
            if node.type in _KOTLIN_TYPE_NODES
        )
    return {name for name in names if name}


def _kotlin_type_name(node: Node, data: bytes) -> str:
    """The written name of a Kotlin `class`/`interface`/`object` declaration, else `""`."""
    ident = _first_child_of_types(node, ("type_identifier", "simple_identifier"))
    return _node_text(ident, data).strip() if ident is not None else ""


def _extract_go_imports(tree: Any, data: bytes) -> list[tuple[str, str, bool]]:
    """Return list of (import_path, alias_or_dir_name, alias_was_written)."""
    out: list[tuple[str, str, bool]] = []

    def enter(node: Any) -> list[Any]:
        if node.type == "import_spec":
            path_node = node.child_by_field_name("path")
            name_node = node.child_by_field_name("name")
            if path_node is not None:
                imp_path = _node_text(path_node, data).strip().strip('"`')
                alias = _node_text(name_node, data).strip() if name_node is not None else ""
                written = bool(alias)
                if not alias:
                    alias = imp_path.rsplit("/", 1)[-1]
                out.append((imp_path, alias, written))
            return []
        return node.children

    _walk_nodes(tree.root_node, enter)
    return out


def _extract_go_package(tree: Node, data: bytes) -> str:
    """The `package x` clause: `package foo_test` is a different package from `package foo`."""
    clause = _first_child_of_types(tree.root_node, ("package_clause",))
    if clause is None:
        return ""
    ident = _first_child_of_types(clause, ("package_identifier",))
    return _node_text(ident, data).strip() if ident is not None else ""


@dataclass
class _PackageIndex:
    """The lookups the import pass resolves names against."""

    jvm_by_fqn: dict[str, str] = field(default_factory=dict)
    jvm_by_pkg: dict[str, list[str]] = field(default_factory=dict)
    go_by_dir: dict[str, list[str]] = field(default_factory=dict)
    packages: dict[str, str] = field(default_factory=dict)

    @classmethod
    def of(cls, files: list[tuple[str, str]]) -> _PackageIndex:
        index = cls()
        for path, lang in files:
            if lang == "go" and not path.endswith("_test.go"):
                index.go_by_dir.setdefault(os.path.dirname(path), []).append(path)
        return index

    def add_package(self, path: str, lang: str, package: str) -> None:
        """Record the package a JVM or Go file declares."""
        if not package:
            return
        self.packages[path] = package
        if lang in _JVM_LANGS:
            stem = os.path.splitext(os.path.basename(path))[0]
            self.jvm_by_fqn[f"{package}.{stem}"] = path
            self.jvm_by_pkg.setdefault(package, []).append(path)


def declared_package(lang: str, tree: Tree, data: bytes) -> str:
    return _extract_go_package(tree, data) if lang == "go" else _extract_jvm_package_and_imports(tree, data, lang)[0]


@dataclass
class CRead:
    """What a C or C++ file says by itself: the text of its includes, and what it declares."""

    includes: list[str]
    declares: FileImports


def _parsed(path: str, lang: str, text: str) -> tuple[Tree | None, bytes]:
    return _parse_tree(text, "cpp" if lang == "c" and path.lower().endswith(".h") else lang)


@dataclass
class PolyglotImports:
    """What the imports of the project's non-Python files bind and link."""

    edges: list[ImportEdge]
    file_imports: dict[str, FileImports]
    rebound: set[str]  # the files whose imports were resolved again


class _ImportReader:
    """Reads one file at a time: a tree takes many times the size of its file."""

    def __init__(
        self, root: Path, files: list[FileEntry], read_text_fn: Callable[[Path], str], memory: ScanMemory
    ) -> None:
        self._root = root
        self._read_text = read_text_fn
        self._memory = memory
        self.known_files = frozenset(f.rel_path for f in files)
        self.languages = [(f.rel_path, lang) for f in files if (lang := lang_for_path(f.rel_path)) is not None]
        self.packages = _PackageIndex.of(self.languages)
        self._go_module = _read_go_module_path(root)
        self._by_name: dict[str, list[str]] = {}
        for path in files:
            self._by_name.setdefault(os.path.basename(path.rel_path), []).append(path.rel_path)
        self._rests_on: dict[str, str] = {}

    def _tree(self, path: str, lang: str) -> tuple[Tree | None, bytes]:
        return _parsed(path, lang, self._read_text(self._root / path))

    def package(self, path: str, lang: str) -> str:
        def read() -> str:
            tree, data = self._tree(path, lang)
            return declared_package(lang, tree, data) if tree is not None else ""

        return self._memory.recall("package", path, read)

    def js_module(self, path: str, lang: str) -> JsRead | None:
        def read() -> JsRead | None:
            tree, data = self._tree(path, lang)
            return read_js_module(tree, data) if tree is not None else None

        return self._memory.recall("js", path, read)

    def bound(self, path: str, lang: str) -> tuple[FileImports | None, list[str], bool]:
        """What the imports of a file bind, the files it links to, and whether that was worked out anew."""
        rests_on = self._environment(lang)
        found = self._memory.remembered("bound", path)
        if found and found[0][0] == rests_on:
            _, bound, targets = found[0]
            if bound is not None:
                bound.file_set = self.known_files
            return bound, targets, False
        targets: list[str] = []
        bound = self._bind(path, lang, targets)
        # The list of all files is the same for each, so it is not stored with each.
        stored = replace(bound, file_set=frozenset()) if bound is not None else None
        self._memory.keep("bound", path, (rests_on, stored, targets))
        return bound, targets, True

    def _environment(self, lang: str) -> str:
        """A hash of what resolving an import in *lang* rests on besides the file itself."""
        if not self._memory.active:
            return ""
        group = "c" if lang in _C_CPP_LANGS else "jvm" if lang in _JVM_LANGS else lang
        if group not in self._rests_on:
            packages = self.packages
            self._rests_on[group] = digest({
                "c": lambda: self.known_files,
                "go": lambda: [self._go_module, packages.go_by_dir, packages.packages],
                "jvm": lambda: [packages.jvm_by_fqn, packages.jvm_by_pkg, packages.packages],
                "rust": lambda: [p for p in sorted(self.known_files) if p.endswith((".rs", "Cargo.toml"))],
            }[group]())
        return self._rests_on[group]

    def _bind(self, path: str, lang: str, targets: list[str]) -> FileImports | None:
        def add_edge(source: str, target: str) -> None:
            if target and target != source:
                targets.append(target)

        if lang in _C_CPP_LANGS:
            read = self._memory.recall("c", path, lambda: self._read_c(path, lang))
            return _bind_c(path, read, self.known_files, self._by_name, add_edge) if read is not None else None
        tree, data = self._tree(path, lang)
        if tree is None:
            return None
        bound = FileImports(package=self.packages.packages.get(path, ""), file_set=self.known_files)
        bound.class_fields = class_field_table(tree.root_node, data, lang)
        if lang in _JVM_LANGS:
            _bind_jvm(path, lang, tree, data, add_edge, bound, self.packages)
        elif lang == "go":
            _bind_go(path, tree, data, add_edge, bound, self.packages, self._go_module)
        elif lang == "rust":
            bind_rust_imports(path, tree, data, self.known_files, add_edge, bound)
        return bound

    def _read_c(self, path: str, lang: str) -> CRead | None:
        text = self._read_text(self._root / path)
        tree, data = _parsed(path, lang, text)
        if tree is None:
            return None
        bound = FileImports(class_fields=class_field_table(tree.root_node, data, lang))
        includes = _extract_c_includes(tree, data)
        if lang == "c":
            if path.lower().endswith(".h"):  # parsed as C++, which misreads a macro before a name
                tree, data = _parse_tree(data.decode("utf-8", errors="replace"), "c")
            if tree is not None:
                record_c_functions(tree.root_node, data, bound)
        return CRead(includes, bound)


def extract_polyglot_imports(
    root: Path,
    files: list[FileEntry],
    read_text_fn: Callable[[Path], str],
    js_modules: JsModules,
    memory: ScanMemory | None = None,
) -> tuple[list[ImportEdge], dict[str, FileImports]]:
    """Extract intra-repo ImportEdges and per-file name bindings for all Tier-1 non-Python files."""
    found = read_polyglot_imports(root, files, read_text_fn, js_modules, memory or ScanMemory())
    return found.edges, found.file_imports


def read_polyglot_imports(
    root: Path,
    files: list[FileEntry],
    read_text_fn: Callable[[Path], str],
    js_modules: JsModules,
    memory: ScanMemory,
) -> PolyglotImports:
    """The imports of all Tier-1 non-Python files; a file that *memory* knows is not read.

    A bound local name maps to `ImportTarget`s, not to plain files: one Go package, Kotlin
    package or Java package import binds a name to every file of the package, each holding the
    original name the local name stands for (#1523). *js_modules* reads every TypeScript and
    JavaScript file first, because a name can pass through files that re-export it.
    """
    result = PolyglotImports([], {}, set())
    if not is_treesitter_available():
        return result
    reader = _ImportReader(root, files, read_text_fn, memory)
    links: dict[tuple[str, str], None] = {}
    for path, lang in reader.languages:
        # First what other files are resolved against: exports, and the packages files declare.
        with suppress(OSError):
            if lang in _TS_JS_LANGS:
                if (read := reader.js_module(path, lang)) is not None:
                    result.file_imports[path] = FileImports(file_set=reader.known_files)  # `JsModules` has them
                    links.update(((path, target), None) for target in js_modules.add_read(path, read))
            elif lang in _JVM_LANGS or lang == "go":
                reader.packages.add_package(path, lang, reader.package(path, lang))
    for path, lang in reader.languages:
        if lang in _TS_JS_LANGS:
            continue
        with suppress(OSError):
            bound, targets, anew = reader.bound(path, lang)
            if anew:
                result.rebound.add(path)
            if bound is not None:
                result.file_imports[path] = bound
                links.update(((path, target), None) for target in targets)
    result.edges = [ImportEdge(source_path=source, target_path=target) for source, target in links]
    return result


def _bind_jvm(
    rel_path: str, lang: str, tree: Node, data: bytes,
    add_edge: Callable[[str, str], None], bound: FileImports, index: _PackageIndex,
) -> None:
    bound.top_level_types = _jvm_top_level_types(tree.root_node, data, lang)
    _, imports = _extract_jvm_imports(tree, data)
    for path, alias in imports:
        if path.endswith(".*"):
            for tgt in index.jvm_by_pkg.get(path[:-2], ()):
                add_edge(rel_path, tgt)
                bound.open_file((), tgt)
        elif path in index.jvm_by_fqn:
            tgt = index.jvm_by_fqn[path]
            sym = path.rsplit(".", 1)[-1]
            add_edge(rel_path, tgt)
            bound.bind((), alias or sym, ImportTarget(tgt, sym))
        else:
            _bind_jvm_member(rel_path, path, alias, add_edge, bound, index)


def _bind_jvm_member(
    rel_path: str, path: str, alias: str, add_edge: Callable[[str, str], None],
    bound: FileImports, index: _PackageIndex,
) -> None:
    """`import x.C.m` and `import static x.C.m` bind m to the member m of the class C."""
    parent, sym = path.rsplit(".", 1) if "." in path else ("", path)
    if parent in index.jvm_by_fqn:
        tgt = index.jvm_by_fqn[parent]
        add_edge(rel_path, tgt)
        owner = parent.rsplit(".", 1)[-1]
        bound.bind((), alias or sym, ImportTarget(tgt, sym, owner=owner))
    elif parent in index.jvm_by_pkg:
        for tgt in index.jvm_by_pkg[parent]:
            add_edge(rel_path, tgt)
            bound.bind((), alias or sym, ImportTarget(tgt, sym))
    else:
        bound.bind_external((), alias or sym)


def _bind_go(
    rel_path: str, tree: Node, data: bytes, add_edge: Callable[[str, str], None],
    bound: FileImports, index: _PackageIndex, go_module: str,
) -> None:
    if rel_path.endswith("_test.go"):
        for tgt in index.go_by_dir.get(os.path.dirname(rel_path), ()):
            add_edge(rel_path, tgt)
    for imp_path, alias, written in _extract_go_imports(tree, data):
        rel_dir = _go_import_dir(imp_path, go_module, index.go_by_dir)
        targets = index.go_by_dir.get(rel_dir, ()) if rel_dir is not None else ()
        if not targets and alias not in (".", "_"):
            bound.bind_external((), alias)
        for tgt in targets:
            add_edge(rel_path, tgt)
            if alias == ".":
                bound.open_file((), tgt)
            elif alias and alias not in ("*", "_"):
                bound.bind((), _go_local_name(alias, tgt, index, written), ImportTarget(tgt, ""))


def _go_local_name(alias: str, target: str, index: _PackageIndex, written: bool) -> str:
    """A written alias binds itself; an unaliased import binds the declared package name."""
    if written:
        return alias
    return index.packages.get(target, "") or alias


def _go_import_dir(
    imp_path: str, go_module: str, go_by_dir: dict[str, list[str]]
) -> str | None:
    """The repo directory an import path names, or None when no indexed package matches."""
    if go_module and imp_path.startswith(go_module + "/"):
        return imp_path[len(go_module) + 1 :]
    if go_module and imp_path == go_module:
        return ""
    for cand_dir in go_by_dir:
        if cand_dir and imp_path.endswith("/" + cand_dir):
            return cand_dir
    return None


def _bind_c(
    rel_path: str, read: CRead, file_set: frozenset[str], by_name: Mapping[str, list[str]],
    add_edge: Callable[[str, str], None],
) -> FileImports:
    bound = replace(read.declares, open_files={}, direct_files={}, file_set=file_set)
    for inc_path in read.includes:
        tgt = _resolve_c_include(rel_path, inc_path, file_set, by_name)
        if not tgt:
            continue
        add_edge(rel_path, tgt)
        bound.open_file((), tgt)
        # A header's companion .c/.cpp holds the definitions the includer reaches (#1077).
        companion = _c_companion(tgt, file_set, rel_path)
        if companion:
            add_edge(rel_path, companion)
            bound.open_file((), companion, companion=True)
    return bound


def _c_companion(target: str, file_set: Collection[str], importer: str) -> str:
    """The .c/.cpp implementation beside an included header, when the repo holds one."""
    stem, ext = os.path.splitext(target)
    if ext not in (".h", ".hpp", ".hh", ".hxx"):
        return ""
    for impl_ext in (".c", ".cpp", ".cc", ".cxx"):
        companion = stem + impl_ext
        if companion in file_set and companion != importer:
            return companion
    return ""


def _extract_c_includes(tree: Any, data: bytes) -> list[str]:
    includes: list[str] = []

    def enter(node: Any) -> list[Any]:
        if node.type == "preproc_include":
            p_node = node.child_by_field_name("path")
            if p_node is not None:
                raw = _node_text(p_node, data).strip()
                if len(raw) >= 2 and (
                    (raw[0] == '"' and raw[-1] == '"')
                    or (raw[0] == "<" and raw[-1] == ">")
                ):
                    inc = raw[1:-1].strip()
                    if inc:
                        includes.append(inc)
            return []
        return node.children

    _walk_nodes(tree.root_node, enter)
    return includes


def _resolve_c_include(
    importer: str, inc_path: str, file_set: Collection[str], by_name: Mapping[str, list[str]] | None = None
) -> str | None:
    """The file an include names; *by_name* lists the files of each base name, to search fewer."""
    inc_norm = inc_path.replace("\\", "/").lstrip("/")
    base_dir = os.path.dirname(importer)
    rel_joined = os.path.normpath(os.path.join(base_dir, inc_norm)).replace("\\", "/")
    if rel_joined.startswith("./"):
        rel_joined = rel_joined[2:]
    for cand in (rel_joined, inc_norm, f"include/{inc_norm}", f"include/uapi/{inc_norm}"):
        if cand in file_set and cand != importer:
            return cand
    suffix = "/" + inc_norm
    candidates = file_set if by_name is None else by_name.get(os.path.basename(inc_norm), ())
    matches = [p for p in candidates if p.endswith(suffix) and p != importer]
    if len(matches) == 1:
        return matches[0]
    return None
