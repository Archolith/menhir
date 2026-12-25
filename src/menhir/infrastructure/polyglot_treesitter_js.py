"""Which file a TypeScript or JavaScript import means, and which function an imported name is.

Part of menhir.infrastructure.polyglot_treesitter.

A relative import names its file. Any other needs the project's own configuration: `paths` and `baseUrl`
in `tsconfig.json` or `jsconfig.json`, or the `package.json` of a package in the same repository. A name
can then pass through several modules that re-export it, under other names, before the one that defines it.
Nothing here guesses: a name with no certain target has none.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from menhir.infrastructure.project_scanner_core import ScanPathRefused

if TYPE_CHECKING:
    from tree_sitter import Node, Tree

#: Pages that import project code but are not parsed, so what they use is unknown.
_UNREAD_PAGES = (".astro", ".svelte", ".vue")
#: No npm package can have such a name, so the import means a file of this project.
_LOCAL_PREFIXES = ("@/", "~/", "#", "$lib/")
_EXTENSIONS = (".ts", ".tsx", ".mts", ".js", ".jsx", ".mjs", ".cts", ".cjs", ".d.ts", ".d.mts")
_INDEX_FILES = tuple(f"index{ext}" for ext in (".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".d.ts"))
_EMITTED = re.compile(r"\.(?:d\.[mc]?ts|mjs|cjs|js|jsx)$")
#: Folders that builds write to. `./dist/types/x.d.ts` in a manifest is `src/x.ts` in the repository.
_BUILD_DIRS = frozenset({"build", "cjs", "dist", "es", "esm", "lib", "out", "types"})
#: The `exports` conditions a TypeScript import uses. The others apply only when these lead nowhere.
_CONDITIONS = frozenset({"default", "import", "module", "node", "source", "types"})
_DEPENDENCY_TABLES = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
_LOCAL_VERSIONS = ("workspace:", "link:", "file:", "portal:")
_JSON_COMMENT = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', re.DOTALL)
_JSON_TRAILING_COMMA = re.compile(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])')
_MAX_EXTENDS = 10
#: Text that a file needs to import a module below its top level.
_NESTED_IMPORT = re.compile(rb"\b(?:require|import)\s*\(|\b(?:module|namespace)\b[^;\n]*\{")

#: The whole module, as `import * as x` binds it.
_NAMESPACE = "*"


class JsRef(NamedTuple):
    """A top-level name of a file, or the module itself when *name* is `*`."""

    path: str
    name: str


class _Import(NamedTuple):
    specifier: str
    name: str  # what the other module calls it: a name, "default" or "*"


@dataclass
class _Module:
    """What one file imports and exports."""

    imports: dict[str, _Import] = field(default_factory=dict)  # local name -> what it stands for
    local_exports: dict[str, str] = field(default_factory=dict)  # exported name -> local name
    re_exports: dict[str, _Import] = field(default_factory=dict)  # exported name -> `export {..} from`
    stars: list[str] = field(default_factory=list)  # specifiers of `export * from`
    has_exports: bool = False


@dataclass(frozen=True)
class _Aliases:
    """`compilerOptions.paths` and `baseUrl` that apply to a folder, as repository paths."""

    paths: tuple[tuple[str, tuple[str, ...]], ...] = ()
    base_url: str | None = None


@dataclass(frozen=True)
class _Package:
    directory: str  # "" for the repository root
    manifest: dict[str, Any]

    @property
    def name(self) -> str:
        name = self.manifest.get("name")
        return name if isinstance(name, str) else ""

    def version_of(self, name: str) -> str | None:
        """The version this manifest asks for; a local one wins over a published range."""
        found = [
            table[name] for key in _DEPENDENCY_TABLES
            if isinstance(table := self.manifest.get(key), dict) and isinstance(table.get(name), str)
        ]
        return next((v for v in found if v.startswith(_LOCAL_VERSIONS)), found[0] if found else None)


@dataclass(frozen=True)
class _Workspace:
    directory: str
    patterns: tuple[str, ...]
    links_by_version: bool  # npm and Yarn link a member for a plain version too; pnpm does not

    def holds(self, directory: str) -> bool:
        if directory == self.directory:
            return True
        prefix = f"{self.directory}/" if self.directory else ""
        if not directory.startswith(prefix):
            return False
        inside = directory[len(prefix):]
        wanted = [p for p in self.patterns if not p.startswith("!")]
        refused = [p[1:] for p in self.patterns if p.startswith("!")]
        return _matches_any(inside, wanted) and not _matches_any(inside, refused)


def _matches_any(path: str, patterns: Iterable[str]) -> bool:
    return any(_glob(p).fullmatch(path) for p in patterns)


@cache
def _glob(pattern: str) -> re.Pattern[str]:
    parts = re.split(r"(\*\*/?|\*)", pattern.removeprefix("./").rstrip("/"))
    rules = {"**": ".*", "**/": "(?:.*/)?", "*": "[^/]*"}
    return re.compile("".join(rules.get(part, re.escape(part)) for part in parts))


def _parse_json(text: str) -> dict[str, Any]:
    """An object from JSON with comments and trailing commas, or an empty one."""
    text = _JSON_COMMENT.sub(lambda m: m.group(1) or " ", text.removeprefix("\ufeff"))
    text = _JSON_TRAILING_COMMA.sub(lambda m: m.group(1) or "", text)
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _join(directory: str, path: str) -> str | None:
    """*path* from *directory* as a repository path, or None when it leaves the repository."""
    if path.startswith("/"):
        return None
    joined = os.path.normpath(f"{directory or '.'}/{path}").replace("\\", "/")
    if joined == ".." or joined.startswith("../"):
        return None
    return "" if joined == "." else joined


def _parents(directory: str) -> Iterator[str]:
    """*directory*, then each folder above it, down to the repository root ("")."""
    while directory:
        yield directory
        directory = directory.rpartition("/")[0]
    yield ""


def _strings(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _match_pattern(name: str, patterns: Iterable[str]) -> tuple[str, str] | None:
    """The pattern *name* matches and what its `*` stands for: an exact one, else the longest prefix."""
    best: tuple[str, str] | None = None
    longest = -1
    for pattern in patterns:
        if pattern == name:
            return pattern, ""
        prefix, star, suffix = pattern.partition("*")
        if (
            star and len(prefix) > longest and len(name) >= len(prefix) + len(suffix)
            and name.startswith(prefix) and name.endswith(suffix)
        ):
            best, longest = (pattern, name[len(prefix):len(name) - len(suffix)]), len(prefix)
    return best


class JsModules:
    """Resolves imports between the project's TypeScript and JavaScript files."""

    def __init__(self, root: Path, files: Iterable[str], read_text: Callable[[Path], str]) -> None:
        self._root = root
        self._read_text = read_text
        self._files = frozenset(files)
        self._modules: dict[str, _Module] = {}
        self._targets: dict[tuple[str, str], str | None] = {}
        self._refs: dict[JsRef, JsRef | None] = {}
        self._configs: dict[str, dict[str, Any] | None] = {}
        self._folder_aliases: dict[str, tuple[_Aliases, ...]] = {}
        self._packages: dict[str, _Package | None] = {}
        self._workspaces: dict[str, _Workspace | None] = {}
        self._named: dict[str, list[_Package]] | None = None
        #: Files that import project code in a way that leaves the imported file unknown.
        self.unfollowed: set[str] = {f for f in self._files if f.endswith(_UNREAD_PAGES)}

    # --- reading a file ---------------------------------------------------------------------------

    def add(self, path: str, tree: Tree, data: bytes) -> list[str]:
        """Read one file's imports and exports. Returns the files it imports."""
        module = self._modules[path] = _Module()
        for node in tree.root_node.children:
            _read_statement(node, data, module)
        targets = (self.target(path, specifier) for specifier in _specifiers(tree.root_node, data))
        return [t for t in dict.fromkeys(targets) if t]

    # --- names ------------------------------------------------------------------------------------

    def is_imported(self, path: str, name: str) -> bool:
        module = self._modules.get(path)
        return module is not None and name in module.imports

    def imported(self, path: str, name: str) -> JsRef | None:
        """What *name*, imported by *path*, is defined as in the project."""
        module = self._modules.get(path)
        found = module.imports.get(name) if module else None
        return self._follow(path, found) if found else None

    def exported(self, path: str, name: str) -> JsRef | None:
        """What *path* exports as *name*, followed to the file that defines it."""
        ref = JsRef(path, name)
        if ref not in self._refs:
            self._refs[ref] = None  # a cycle of re-exports ends here
            self._refs[ref] = self._exported(path, name)
        return self._refs[ref]

    def _exported(self, path: str, name: str) -> JsRef | None:
        module = self._modules.get(path)
        if module is None:
            return None
        if local := module.local_exports.get(name):
            return self.imported(path, local) if local in module.imports else JsRef(path, local)
        if found := module.re_exports.get(name):
            return self._follow(path, found)
        if not module.has_exports:
            return JsRef(path, name)  # CommonJS: `exports.name` is taken to be the function of that name
        if name == "default":
            return None
        starred = {self.exported(t, name) for s in module.stars if (t := self.target(path, s))} - {None}
        return starred.pop() if len(starred) == 1 else None

    def _follow(self, path: str, found: _Import) -> JsRef | None:
        target = self.target(path, found.specifier)
        if target is None:
            return None
        return JsRef(target, _NAMESPACE) if found.name == _NAMESPACE else self.exported(target, found.name)

    # --- files ------------------------------------------------------------------------------------

    def target(self, importer: str, specifier: str) -> str | None:
        """The project file *specifier* means in *importer*, or None."""
        folder = importer.rpartition("/")[0]
        key = (folder, specifier)
        if key not in self._targets:
            self._targets[key] = self._find(folder, specifier, importer)
        elif self._targets[key] is None and self._is_unfollowed(folder, specifier):
            self.unfollowed.add(importer)
        found = self._targets[key]
        return None if found == importer else found

    def _find(self, folder: str, specifier: str, importer: str) -> str | None:
        if specifier.startswith("."):
            return self._file_at(_join(folder, specifier))
        for aliases in self._aliases(folder):
            if found := self._by_alias(aliases, specifier):
                return found
        if specifier.startswith("#") and (found := self._by_package_import(folder, specifier)):
            return found
        package = self._package_for(folder, specifier)
        found = self._by_package(package, specifier) if package else None
        if found is None and self._is_unfollowed(folder, specifier):
            self.unfollowed.add(importer)
        return found

    def _is_unfollowed(self, folder: str, specifier: str) -> bool:
        """True when *specifier* means a file of this project, and nothing says which one.

        A relative path or an alias says which file. When that file is missing, it was generated or left
        out of the index, so no indexed file lost a dependent.
        """
        if specifier.startswith(".") or os.path.splitext(specifier)[1] in (".css", ".scss", ".svg", ".json"):
            return False
        if any(
            (m := _match_pattern(specifier, (p for p, _ in a.paths))) and m[0] != "*" for a in self._aliases(folder)
        ):
            return False
        return specifier.startswith(_LOCAL_PREFIXES) or self._package_for(folder, specifier) is not None

    def _file_at(self, path: str | None) -> str | None:
        """The file an extensionless or emitted path stands for."""
        if path is None:
            return None
        if path in self._files:
            return path
        stem = _EMITTED.sub("", path)
        for ext in _EXTENSIONS:
            for base in dict.fromkeys((path, stem)):
                if base + ext in self._files:
                    return base + ext
        prefix = f"{path}/" if path else ""
        return next((prefix + name for name in _INDEX_FILES if prefix + name in self._files), None)

    # --- tsconfig ---------------------------------------------------------------------------------

    def _by_alias(self, aliases: _Aliases, specifier: str) -> str | None:
        if match := _match_pattern(specifier, (pattern for pattern, _ in aliases.paths)):
            pattern, star = match
            for target in dict(aliases.paths)[pattern]:
                if found := self._file_at(_join("", target.replace("*", star))):
                    return found
        return self._file_at(_join(aliases.base_url, specifier)) if aliases.base_url is not None else None

    def _aliases(self, folder: str) -> tuple[_Aliases, ...]:
        """The aliases of the nearest `tsconfig.json` or `jsconfig.json`, and of the projects it references."""
        if folder not in self._folder_aliases:
            found: tuple[_Aliases, ...] = ()
            for directory in _parents(folder):
                config = next(
                    (c for n in ("tsconfig.json", "jsconfig.json") if self._config(c := f"{directory}/{n}".lstrip("/"))),
                    None,
                )
                if config:
                    found = self._config_aliases(config, directory)
                    break
            self._folder_aliases[folder] = found
        return self._folder_aliases[folder]

    def _config_aliases(self, config: str, directory: str) -> tuple[_Aliases, ...]:
        found = [self._merged(config, directory, _MAX_EXTENDS)]
        references = (self._config(config) or {}).get("references")
        for reference in references if isinstance(references, list) else ():
            target = reference.get("path") if isinstance(reference, dict) else None
            path = _join(directory, target) if isinstance(target, str) else None
            if path is not None:
                path = path if path.endswith(".json") else f"{path}/tsconfig.json".lstrip("/")
                # A reference to another folder is that folder's own project.
                if path.rpartition("/")[0] == directory:
                    found.append(self._merged(path, directory, _MAX_EXTENDS))
        return tuple(dict.fromkeys(a for a in found if a != _Aliases()))

    def _merged(self, config: str, leaf: str, depth: int) -> _Aliases:
        """The aliases of one config over those of the configs it extends."""
        raw = self._config(config)
        if raw is None or depth == 0:
            return _Aliases()
        directory = config.rpartition("/")[0]
        inherited = _Aliases()
        extends = raw.get("extends")
        for parent in [extends] if isinstance(extends, str) else _strings(extends):
            if path := self._extended(directory, parent):
                above = self._merged(path, leaf, depth - 1)
                inherited = _Aliases(
                    above.paths or inherited.paths,
                    above.base_url if above.base_url is not None else inherited.base_url,
                )
        options = raw.get("compilerOptions")
        options = options if isinstance(options, dict) else {}

        def place(path: str, base: str) -> str | None:
            if path.startswith("${configDir}"):
                return _join(leaf, "." + path.removeprefix("${configDir}"))
            return _join(base, path)

        base_url = options.get("baseUrl")
        base = place(base_url, directory) if isinstance(base_url, str) else inherited.base_url
        paths = options.get("paths")
        if not isinstance(paths, dict):
            return _Aliases(inherited.paths, base)
        origin = base if base is not None else directory
        return _Aliases(
            tuple(
                (pattern, tuple(p for t in _strings(targets) if (p := place(t, origin)) is not None))
                for pattern, targets in paths.items()
            ),
            base,
        )

    def _extended(self, directory: str, parent: str) -> str | None:
        if parent.startswith("."):
            path = _join(directory, parent)
        else:
            package = self._package_for(directory, parent)
            path = _join(package.directory, parent[len(package.name) + 1:] or "tsconfig.json") if package else None
        if path is None:
            return None
        return path if path.endswith(".json") else f"{path}.json"

    def _config(self, path: str) -> dict[str, Any] | None:
        if path not in self._configs:
            text = self._read(path)
            self._configs[path] = None if text is None else _parse_json(text)
        return self._configs[path]

    def _read(self, path: str) -> str | None:
        """The text of a configuration file, or None when the scan did not select one there.

        Any other failure ends the scan. Without the file its aliases would look gone, and the links they
        made would be removed.
        """
        full = self._root / path
        if not os.path.lexists(full):
            return None
        try:
            return self._read_text(full)
        except ScanPathRefused:
            return None

    # --- packages in the repository ---------------------------------------------------------------

    def _package(self, directory: str) -> _Package | None:
        if directory not in self._packages:
            text = self._read(f"{directory}/package.json".lstrip("/"))
            self._packages[directory] = None if text is None else _Package(directory, _parse_json(text))
        return self._packages[directory]

    def _package_for(self, folder: str, specifier: str) -> _Package | None:
        """The repository's own package that *specifier* names in *folder*, if that is the copy it gets."""
        parts = specifier.split("/")
        name = "/".join(parts[:2]) if specifier.startswith("@") else parts[0]
        if name not in self._packages_by_name():
            return None
        for directory in _parents(folder):
            package = self._package(directory)
            if package is None:
                continue
            if package.name == name:
                return package
            version = package.version_of(name)
            if version is None:
                continue
            kind, _, location = version.partition(":")
            if kind in ("file", "link", "portal"):
                path = _join(directory, location)
                return self._package(path) if path is not None else None
            if kind == "workspace":
                return self._member(directory, name)
            workspace = self._workspace(directory)
            return self._member(directory, name) if workspace and workspace.links_by_version else None
        return self._member(folder, name)

    def _packages_by_name(self) -> dict[str, list[_Package]]:
        if self._named is None:
            self._named = {}
            for path in sorted(self._files):
                if path.rpartition("/")[2] == "package.json":
                    package = self._package(path.rpartition("/")[0])
                    if package and package.name:
                        self._named.setdefault(package.name, []).append(package)
        return self._named

    def _member(self, folder: str, name: str) -> _Package | None:
        """The one package called *name* in the workspace that holds *folder*."""
        workspace = self._workspace(folder)
        if workspace is None:
            return None
        found = [p for p in self._packages_by_name().get(name, ()) if workspace.holds(p.directory)]
        return found[0] if len(found) == 1 else None

    def _workspace(self, folder: str) -> _Workspace | None:
        """The nearest workspace that has the package around *folder* as a member."""
        if folder not in self._workspaces:
            own = next((d for d in _parents(folder) if self._package(d)), None)
            found = None
            for directory in _parents(own) if own is not None else ():
                workspace = self._declared_workspace(directory)
                if workspace and own is not None and workspace.holds(own):
                    found = workspace
                    break
            self._workspaces[folder] = found
        return self._workspaces[folder]

    def _declared_workspace(self, directory: str) -> _Workspace | None:
        text = self._read(f"{directory}/pnpm-workspace.yaml".lstrip("/"))
        if text is not None:
            return _Workspace(directory, tuple(_pnpm_members(text)), links_by_version=False)
        package = self._package(directory)
        members = package.manifest.get("workspaces") if package else None
        if isinstance(members, dict):
            members = members.get("packages")
        return _Workspace(directory, tuple(_strings(members)), links_by_version=True) if members else None

    def _by_package_import(self, folder: str, specifier: str) -> str | None:
        """`#name`, from the `imports` of the package around *folder*."""
        package = next((p for d in _parents(folder) if (p := self._package(d))), None)
        entries = package.manifest.get("imports") if package else None
        if package is None or not isinstance(entries, dict):
            return None
        targets = _entry_targets(entries, specifier)
        return next((f for t in targets if (f := self._source_of(package.directory, t))), None)

    def _by_package(self, package: _Package, specifier: str) -> str | None:
        inside = specifier[len(package.name) + 1:]
        exports = package.manifest.get("exports")
        if exports is not None:
            entries = exports if isinstance(exports, dict) and any(k.startswith(".") for k in exports) else {".": exports}
            targets = _entry_targets(entries, f"./{inside}" if inside else ".")
        elif inside:
            targets = [inside]
        else:
            fields = ("source", "types", "typings", "module", "main")
            targets = [t for f in fields if isinstance(t := package.manifest.get(f), str)] or ["index", "src/index"]
        return next((f for t in targets if (f := self._source_of(package.directory, t))), None)

    def _source_of(self, directory: str, target: str) -> str | None:
        """The file a manifest's *target* is, or is built from."""
        if found := self._file_at(_join(directory, target)):
            return found
        parts = target.removeprefix("./").split("/")
        if parts[0] not in _BUILD_DIRS:
            return None
        while len(parts) > 1 and parts[0] in _BUILD_DIRS:
            parts = parts[1:]
        rest = "/".join(parts)
        return self._file_at(_join(directory, f"src/{rest}")) or self._file_at(_join(directory, rest))


def _entry_targets(entries: dict[str, Any], key: str) -> list[str]:
    """The paths an `exports` or `imports` table gives for *key*."""
    match = _match_pattern(key, entries)
    return [t.replace("*", match[1]) for t in _export_targets(entries[match[0]])] if match else []


def _export_targets(value: object) -> list[str]:
    """Every path an `exports` entry can lead to, those of the usual conditions first."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [t for v in value for t in _export_targets(v)]
    if not isinstance(value, dict):
        return []
    usual = [t for k, v in value.items() if k in _CONDITIONS for t in _export_targets(v)]
    return usual + [t for k, v in value.items() if k not in _CONDITIONS for t in _export_targets(v)]


def _pnpm_members(text: str) -> list[str]:
    """The `packages:` list of a `pnpm-workspace.yaml`."""
    found: list[str] = []
    listing = False
    for line in text.splitlines():
        entry = re.match(r"""\s*-\s*(?:"([^"]*)"|'([^']*)'|([^\s#]+))""", line)
        if re.match(r"packages\s*:", line):
            listing = True
        elif listing and entry:
            found.append(entry.group(1) or entry.group(2) or entry.group(3) or "")
        elif line.strip() and not line.lstrip().startswith("#"):
            listing = False
    return found


# --- syntax ---------------------------------------------------------------------------------------


def _text(node: Node | None, data: bytes) -> str:
    return data[node.start_byte:node.end_byte].decode("utf-8", errors="replace") if node is not None else ""


def _string(node: Node | None, data: bytes) -> str:
    return _text(node, data).strip().strip("'\"`") if node is not None and node.type == "string" else ""


def _required(node: Node | None, data: bytes) -> str:
    """The specifier of a `require("x")` or `import("x")` call, or ""."""
    if node is None or node.type != "call_expression":
        return ""
    function, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
    if function is None or arguments is None or _text(function, data).strip() not in ("require", "import"):
        return ""
    return next((_string(c, data) for c in arguments.children if c.type == "string"), "")


def _specifiers(root: Node, data: bytes) -> Iterator[str]:
    """Every module a file names in an import, a re-export, a `require` or an `import()`."""
    nested = _NESTED_IMPORT.search(data) is not None  # walking every node takes a third of the scan
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type in ("import_statement", "export_statement", "import_require_clause"):
            if found := _string(node.child_by_field_name("source"), data):
                yield found
                continue
        elif found := _required(node, data):
            yield found
        if nested or node.parent is None or node.type == "import_statement":
            stack.extend(reversed(node.children))


def _pairs(clause: Node, data: bytes, kind: str) -> Iterator[tuple[str, str]]:
    """(name, alias or name) of each `a as b` in an import or export clause."""
    for node in clause.children:
        if node.type == kind:
            name = _text(node.child_by_field_name("name"), data).strip("'\"")
            alias = node.child_by_field_name("alias")
            yield name, _text(alias, data).strip("'\"") if alias is not None else name


def _read_statement(node: Node, data: bytes, module: _Module) -> None:
    if node.type == "import_statement":
        _read_import(node, data, module)
    elif node.type == "export_statement":
        _read_export(node, data, module)
    elif node.type in ("lexical_declaration", "variable_declaration"):
        _read_require(node, data, module)


def _read_import(node: Node, data: bytes, module: _Module) -> None:
    for clause in node.children:
        if clause.type == "import_require_clause":  # import x = require("y")
            name = next((c for c in clause.children if c.type == "identifier"), None)
            if name is not None:
                module.imports[_text(name, data)] = _Import(
                    _string(clause.child_by_field_name("source"), data), _NAMESPACE
                )
    specifier = _string(node.child_by_field_name("source"), data)
    for clause in (c for c in node.children if c.type == "import_clause"):
        for part in clause.children:
            if part.type == "identifier":
                module.imports[_text(part, data)] = _Import(specifier, "default")
            elif part.type == "namespace_import":
                name = next(c for c in part.children if c.type == "identifier")
                module.imports[_text(name, data)] = _Import(specifier, _NAMESPACE)
            elif part.type == "named_imports":
                for name, local in _pairs(part, data, "import_specifier"):
                    module.imports[local] = _Import(specifier, name)


def _read_require(node: Node, data: bytes, module: _Module) -> None:
    """`const x = require("y")` and `const { a, b: c } = require("y")`."""
    for declarator in (c for c in node.children if c.type == "variable_declarator"):
        target = declarator.child_by_field_name("name")
        value = declarator.child_by_field_name("value")
        specifier = _required(value, data)
        if not specifier or target is None:
            continue
        if target.type == "identifier":
            module.imports[_text(target, data)] = _Import(specifier, _NAMESPACE)
        for part in target.children if target.type == "object_pattern" else ():
            if part.type == "shorthand_property_identifier_pattern":
                name = _text(part, data)
                module.imports[name] = _Import(specifier, name)
            elif part.type == "pair_pattern":
                key, local = part.child_by_field_name("key"), part.child_by_field_name("value")
                if local.type == "identifier":
                    module.imports[_text(local, data)] = _Import(specifier, _text(key, data).strip("'\""))


def _read_export(node: Node, data: bytes, module: _Module) -> None:
    module.has_exports = True
    source = _string(node.child_by_field_name("source"), data)
    kinds = {c.type for c in node.children}
    for clause in node.children:
        if clause.type == "export_clause":
            for name, exported in _pairs(clause, data, "export_specifier"):
                if source:
                    module.re_exports[exported] = _Import(source, name)
                else:
                    module.local_exports[exported] = name
        elif clause.type == "namespace_export":  # export * as x from "y"
            module.re_exports[_text(clause.children[-1], data).strip("'\"")] = _Import(source, _NAMESPACE)
    if "*" in kinds and source:
        module.stars.append(source)
    value = node.child_by_field_name("value")
    if value is not None and value.type == "identifier":  # export default x
        module.local_exports["default"] = _text(value, data)
    declaration = node.child_by_field_name("declaration")
    if declaration is None:
        return
    for name in _declared_names(declaration, data):
        module.local_exports["default" if "default" in kinds else name] = name


def _declared_names(declaration: Node, data: bytes) -> Iterator[str]:
    if declaration.type in ("lexical_declaration", "variable_declaration"):
        declarations = [c for c in declaration.children if c.type == "variable_declarator"]
    else:
        declarations = [declaration]
    for node in declarations:
        name = node.child_by_field_name("name")
        if name is not None and name.type in ("identifier", "type_identifier"):
            yield _text(name, data)
