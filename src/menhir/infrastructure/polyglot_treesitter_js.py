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
_PAGE_IMPORT = re.compile(r"""\b(?:from|import|require\s*\(|import\s*\()\s*["']([^"'\n]+)["']""")
#: Folders that builds write to. `./dist/types/x.d.ts` in a manifest is `src/x.ts` in the repository.
_BUILD_DIRS = frozenset({"build", "cjs", "dist", "es", "esm", "lib", "out", "types"})
#: Those of them that hardly ever hold source code.
_OUTPUT_DIRS = frozenset({"build", "dist", "out"})
#: The `exports` conditions a TypeScript import uses. The others apply only when these lead nowhere.
_CONDITIONS = frozenset({"default", "import", "module", "node", "source", "types"})
_DEPENDENCY_TABLES = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
_LOCAL_KINDS = ("file", "link", "portal")
_LOCAL_VERSIONS = ("workspace:", "link:", "file:", "portal:")
_PNPM_LINKS = re.compile(r"^linkWorkspacePackages\s*:\s*(?:true|deep)\b", re.MULTILINE)
_JSON_COMMENT = re.compile(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', re.DOTALL)
_JSON_TRAILING_COMMA = re.compile(r'("(?:\\.|[^"\\])*")|,(?=\s*[}\]])')
_MAX_EXTENDS = 10
_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)(-[^+\s]+)?(?:\+\S*)?")
_COMPARATOR = re.compile(r"(\^|~|>=|<=|>|<|=|)v?(?:(\d+)|[xX*])(?:\.(?:(\d+)|[xX*]))?(?:\.(?:(\d+)|[xX*]))?")
#: Text that a file needs to import a module below its top level.
_NESTED_IMPORT = re.compile(rb"\b(?:require|import)\s*\(|\b(?:module|namespace)\b[^;\n]*\{")

#: Lines that may replace what `module.exports = { .. }` held: one name, or all of them.
_EXPORT_SET = re.compile(rb"""\bexports\s*(?:\.\s*([\w$]+)|\[\s*["']([^"']+)["']\s*\])\s*(?:[-+*/%&|^?]{1,2})?=(?!=)""")
_EXPORTS_SET = re.compile(rb"\bmodule\.exports\s*=(?!=)")
#: `exports` given to a call such as `Object.assign`, kept under another name, or set by a computed one.
_EXPORTS_MIXED = re.compile(
    rb"""\(\s*(?:module\.)?exports\s*,|=\s*module\.exports\b(?!\s*[=.\[(])|\bmodule\s*\["""
    rb"""|\bexports\s*\[(?!\s*["'])[^\[\]]*\]\s*=(?!=)"""
)

#: The whole module, as `import * as x` binds it.
_NAMESPACE = "*"


class JsRef(NamedTuple):
    """A top-level name of a file, or the module itself when *name* is `*`."""

    path: str
    name: str


#: A class that is not in the project.
OUTSIDE = JsRef("", "")


class _Import(NamedTuple):
    specifier: str
    name: str  # what the other module calls it: a name, "default" or "*"


@dataclass
class _Module:
    """What one file imports and exports."""

    imports: dict[str, _Import] = field(default_factory=dict)  # local name -> what it stands for
    local_exports: dict[str, str] = field(default_factory=dict)  # exported name -> local name, "" if it has none
    re_exports: dict[str, _Import] = field(default_factory=dict)  # exported name -> `export {..} from`
    stars: list[str] = field(default_factory=list)  # specifiers of `export * from`
    has_exports: bool = False
    built: dict[str, str] = field(default_factory=dict)  # top-level name -> X of its `new X()`, or its ambient type
    values: set[str] = field(default_factory=set)  # top-level `const`, `let` and `var` names
    typed: set[str] = field(default_factory=set)  # top-level names declared without code; the same name may also have some
    namespaces: dict[str, set[str]] = field(default_factory=dict)  # top-level namespace -> the classes in it
    parents: dict[str, str | None] = field(default_factory=dict)  # top-level class -> its parent, "" or None (unclear)
    members: dict[str, set[str]] = field(default_factory=dict)  # top-level class -> every name in its body
    object_methods: set[str] = field(default_factory=set)  # f of `module.exports = { f() {} }`
    whole: str = ""  # the local name that `module.exports = name` or `export = name` makes the module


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


class _Dependency(NamedTuple):
    """What a package name means in a folder."""

    package: _Package | None = None
    in_repository: bool = False  # True without a package: it is here, but nothing says where


@dataclass(frozen=True)
class _Workspace:
    directory: str
    patterns: tuple[str, ...]
    links_by_version: bool  # npm and Yarn link a member for a plain version too; pnpm only when told to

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
    parts = re.split(r"(\*\*/?|\*|[{},])", pattern.removeprefix("./").rstrip("/"))
    rules = {"**": ".*", "**/": "(?:.*/)?", "*": "[^/]*"}
    if parts.count("{") == parts.count("}") > 0:
        rules |= {"{": "(?:", "}": ")", ",": "|"}
    return re.compile("".join(rules.get(part, re.escape(part)) for part in parts))


def _in_range(wanted: str, version: str) -> bool | None:
    """Whether npm takes *version* for the range *wanted*, or None when that is not clear."""
    have = _VERSION.fullmatch(version.strip())
    if have is None:
        return None
    if wanted.strip().lstrip("^~=v") == version.strip().lstrip("v") or wanted.strip() in ("", "*"):
        return True
    if have[4]:  # a pre-release is only taken when it is asked for
        return False
    number = (int(have[1]), int(have[2]), int(have[3]))
    answers = []
    for option in wanted.split("||"):
        parts = [_COMPARATOR.fullmatch(c) for c in re.sub(r"([<>=~^])\s+", r"\1", option).split()]
        if not parts or None in parts:
            return None
        answers.append(all(_compares(part, number) for part in parts if part))
    return any(answers)


def _compares(comparator: re.Match[str], number: tuple[int, int, int]) -> bool:
    given = tuple(int(n) for n in comparator.groups()[1:] if n is not None)
    sign, start = comparator[1], number[:len(given)]
    if not given:
        return True
    if sign in ("^", "~"):
        fixed = 1 if sign == "^" else 2
        if sign == "^":  # up to the first number that is not zero
            fixed = next((i for i, n in enumerate(given, 1) if n), len(given))
        return number >= given and start[:fixed] == given[:fixed]
    return {"": start == given, "=": start == given, ">": start > given, "<": number < given,
            ">=": number >= given, "<=": start <= given}[sign]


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


def _package_path(specifier: str) -> tuple[str, str]:
    """The package name in *specifier*, and the path inside that package or ""."""
    parts = specifier.split("/")
    size = 2 if specifier.startswith("@") else 1
    return "/".join(parts[:size]), "/".join(parts[size:])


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
        self.unfollowed: set[str] = set()
        for page in sorted(f for f in self._files if f.endswith(_UNREAD_PAGES)):
            self._read_page(page)

    # --- reading a file ---------------------------------------------------------------------------

    def add(self, path: str, tree: Tree, data: bytes) -> list[str]:
        """Read one file's imports and exports. Returns the files it imports."""
        module = self._modules[path] = _Module()
        for node in tree.root_node.children:
            _read_statement(node, data, module)
        _forget_replaced(data, module)
        specifiers = _read_nested(tree.root_node, data)
        targets = [self.target(path, specifier) for specifier in specifiers]
        return [t for t in dict.fromkeys(targets) if t]

    def _read_page(self, page: str) -> None:
        """Count a page that uses a project file, because its code is not read for links."""
        for specifier in _PAGE_IMPORT.findall(self._read(page) or ""):
            if self.target(page, specifier):
                self.unfollowed.add(page)

    # --- names ------------------------------------------------------------------------------------

    def meaning(self, path: str, specifier: str, name: str) -> JsRef | None:
        """What *name* of the module that *path* calls *specifier* is defined as.

        *name* is `*` for the module itself and `default` for its default export.
        """
        return self._follow(path, _Import(specifier, name))

    def built_from(self, ref: JsRef) -> JsRef | None:
        """The class of a value made by `new X()`, `OUTSIDE` for one not in the project.

        None when *ref* is no such value, or its class is itself a value or in a namespace of the file.
        Only for `export`: a later line can replace what `module.exports` holds.
        """
        module = self._modules.get(ref.path)
        if module is None or not module.has_exports:
            return None
        written = module.built.get(ref.name)
        has_code = ref.name in module.values or ref.name in module.parents
        if ref.name in module.typed and not has_code:
            found = self._written(ref.path, written) if written else None
            return found if found and self._is_class(found) else OUTSIDE
        return self._class_named(ref.path, written) if written else None

    def parent(self, ref: JsRef) -> JsRef | None:
        """What the class *ref* extends: `OUTSIDE` for nothing in the project, None when that is unclear."""
        module = self._modules.get(ref.path)
        if module is None:
            return OUTSIDE
        written = module.parents.get(ref.name, None if ref.name in module.values else "")
        return self._class_named(ref.path, written) if written else None if written is None else OUTSIDE

    def _class_named(self, path: str, written: str) -> JsRef | None:
        """The class *written* in *path*, None for one that is itself a value or in a namespace of the file."""
        module = self._modules[path]
        root, dot, _ = written.partition(".")
        if root not in module.imports and root in (module.namespaces if dot else module.values):
            return None
        return self._written(path, written) or OUTSIDE

    def has_member(self, ref: JsRef, name: str) -> bool:
        """Whether the body of the top-level class *ref* has *name*, stored as a symbol or not."""
        module = self._modules.get(ref.path)
        return module is not None and name in module.members.get(ref.name, ())

    def in_namespace(self, ref: JsRef, name: str) -> bool:
        """Whether the class *name* is written in the namespace *ref*."""
        module = self._modules.get(ref.path)
        return module is not None and name in module.namespaces.get(ref.name, ())

    def _is_class(self, ref: JsRef) -> bool:
        module = self._modules.get(ref.path)
        return module is not None and ref.name in module.parents

    def is_object_method(self, ref: JsRef) -> bool:
        """Whether *ref* is written as a method in its file's `module.exports = { .. }`."""
        module = self._modules.get(ref.path)
        return module is not None and ref.name in module.object_methods

    def _written(self, path: str, name: str) -> JsRef | None:
        """What *name* means at the top level of *path*. `x.Type` is `Type` of the module imported as `x`."""
        space, _, member = name.rpartition(".")
        if not space:
            return self._local(path, name, set())
        ref = self._local(path, space, set())
        return self.exported(ref.path, member) if ref and ref.name == _NAMESPACE else None

    def exported(self, path: str, name: str) -> JsRef | None:
        """What *path* exports as *name*, followed to the file that defines it."""
        ref = JsRef(path, name)
        if ref not in self._refs:
            self._refs[ref] = self._exported(path, name, set())
        return self._refs[ref]

    def _exported(self, path: str, name: str, seen: set[JsRef]) -> JsRef | None:
        """*seen* is what this search already looked at, so that modules may re-export each other."""
        module = self._modules.get(path)
        if module is None or JsRef(path, name) in seen:
            return None
        seen.add(JsRef(path, name))
        if (local := module.local_exports.get(name)) is not None:
            return self._local(path, local, seen) if local else None
        if found := module.re_exports.get(name):
            return self._follow(path, found, seen)
        if name == "default" and module.whole:
            return self._local(path, module.whole, seen)
        if name == "default":  # CommonJS has none, and its importers get the whole module
            return None if module.has_exports else JsRef(path, _NAMESPACE)
        if not module.has_exports:
            return JsRef(path, name)  # CommonJS: `exports.name` is taken to be the function of that name
        starred = {self._exported(t, name, seen) for s in module.stars if (t := self.target(path, s))} - {None}
        return starred.pop() if len(starred) == 1 else None

    def _local(self, path: str, name: str, seen: set[JsRef]) -> JsRef | None:
        """What a top-level name of *path* stands for."""
        found = self._modules[path].imports.get(name)
        return self._follow(path, found, seen) if found else JsRef(path, name)

    def _follow(self, path: str, found: _Import, seen: set[JsRef] | None = None) -> JsRef | None:
        target = self.target(path, found.specifier)
        if target is None:
            return None
        if found.name != _NAMESPACE:
            return self.exported(target, found.name) if seen is None else self._exported(target, found.name, seen)
        module = self._modules.get(target)
        if module is not None and module.whole and JsRef(target, _NAMESPACE) not in (seen or ()):
            seen = set() if seen is None else seen
            seen.add(JsRef(target, _NAMESPACE))
            return self._local(target, module.whole, seen)
        return JsRef(target, _NAMESPACE)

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
        if "${" in specifier:  # import(`./pages/${name}`)
            if self._is_unfollowed(folder, specifier):
                self.unfollowed.add(importer)
            return None
        if specifier.startswith("."):
            return self._file_at(_join(folder, specifier))
        for aliases in self._aliases(folder):
            if found := self._by_alias(aliases, specifier):
                return found
        if specifier.startswith("#") and (found := self._by_package_import(folder, specifier)):
            return found
        package = self._dependency(folder, specifier).package
        found = self._by_package(package, specifier) if package else None
        if found is None and self._is_unfollowed(folder, specifier):
            self.unfollowed.add(importer)
        return found

    def _is_unfollowed(self, folder: str, specifier: str) -> bool:
        """True when *specifier* means a file of this project, and nothing says which one.

        A relative path or an alias says which file. When that file is missing, it was generated or left
        out of the index, so no indexed file lost a dependent. Only a build folder may hide a source file.
        """
        if os.path.splitext(specifier)[1] in (".css", ".scss", ".svg", ".json"):
            return False
        if specifier.startswith("."):
            return "${" in specifier
        for aliases in self._aliases(folder):
            match = _match_pattern(specifier, (pattern for pattern, _ in aliases.paths))
            if match and match[0] != "*":
                return any(_OUTPUT_DIRS.intersection(t.split("/")) for t in dict(aliases.paths)[match[0]])
        return specifier.startswith(_LOCAL_PREFIXES) or self._dependency(folder, specifier).in_repository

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
                path = target.replace("*", star)
                if found := self._file_at(_join("", path)) or self._built_from(path):
                    return found
        return self._file_at(_join(aliases.base_url, specifier)) if aliases.base_url is not None else None

    def _aliases(self, folder: str) -> tuple[_Aliases, ...]:
        """The aliases of the nearest `tsconfig.json` or `jsconfig.json`, and of the projects it references."""
        if folder not in self._folder_aliases:
            found: tuple[_Aliases, ...] = ()
            for directory in _parents(folder):
                config = next(
                    (c for n in ("tsconfig.json", "jsconfig.json")
                     if self._config(c := f"{directory}/{n}".lstrip("/")) is not None),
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
            package = self._dependency(directory, parent).package
            path = _join(package.directory, _package_path(parent)[1] or "tsconfig.json") if package else None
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

    def _dependency(self, folder: str, specifier: str) -> _Dependency:
        """What the package that *specifier* names is in *folder*."""
        name, _ = _package_path(specifier)
        for directory in _parents(folder):
            package = self._package(directory)
            if package is None:
                continue
            if package.name == name:
                return _Dependency(package, True)
            version = package.version_of(name)
            if version is not None:
                return self._installed(directory, name, version)
        package = self._member(folder, name)
        return _Dependency(package, package is not None)

    def _installed(self, directory: str, name: str, version: str) -> _Dependency:
        """The package that the manifest in *directory* gets for *version* of *name*."""
        kind, colon, location = version.partition(":")
        if colon and kind == "workspace" and not location.startswith("."):
            other = re.fullmatch(r"(@?[^@]+)@.*", location)  # workspace:other-name@*
            return _Dependency(self._member(directory, other[1] if other else name), True)
        if colon and kind in (*_LOCAL_KINDS, "workspace"):
            path = _join(directory, location)
            package = self._package(path) if path is not None else None
            return _Dependency(package, package is not None or any(f.startswith(f"{path}/") for f in self._files))
        member = self._member(directory, name)
        if member is None or (colon and kind != "catalog") or "/" in version:  # not here, or another package
            return _Dependency()
        own = member.manifest.get("version")
        fits = None if colon else _in_range(version, own) if isinstance(own, str) else True
        workspace = self._workspace(directory)
        linked = fits and workspace is not None and workspace.links_by_version
        # Without a clear answer, such as pnpm's setting in a file that is not read, it counts as unfollowed.
        return _Dependency(member if linked else None, fits is not False)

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
            return _Workspace(directory, tuple(_pnpm_members(text)), _PNPM_LINKS.search(text) is not None)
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
        _, inside = _package_path(specifier)
        exports = package.manifest.get("exports")
        if exports is not None:
            table = isinstance(exports, dict) and any(k.startswith(".") for k in exports)
            entries = exports if table else {".": exports}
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
        while len(parts) > 1 and parts[0] in _BUILD_DIRS:
            parts = parts[1:]
            rest = "/".join(parts)
            if found := self._file_at(_join(directory, f"src/{rest}")) or self._file_at(_join(directory, rest)):
                return found
        return None

    def _built_from(self, path: str) -> str | None:
        """The source of a file in a build folder anywhere below the root."""
        parts = path.split("/")
        at = next((i for i, part in enumerate(parts) if part in _OUTPUT_DIRS), None)
        return self._source_of("/".join(parts[:at]), "/".join(parts[at:])) if at is not None else None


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
        if inline := re.match(r"packages\s*:\s*\[(.*)\]", line):
            found.extend(p.strip().strip("'\"") for p in inline.group(1).split(",") if p.strip())
        elif re.match(r"packages\s*:", line):
            listing = True
        elif listing and entry:
            found.append(entry.group(1) or entry.group(2) or entry.group(3) or "")
        elif line.strip() and not line.lstrip().startswith("#"):
            listing = False
    return found


# --- syntax ---------------------------------------------------------------------------------------

_DECLARATIONS = ("lexical_declaration", "variable_declaration")
_CLASSES = ("class_declaration", "abstract_class_declaration")
_NAMESPACES = ("internal_module", "module")
_PLAIN_NAMES = ("identifier", "member_expression")


def _text(node: Node | None, data: bytes) -> str:
    return data[node.start_byte:node.end_byte].decode("utf-8", errors="replace") if node is not None else ""


def _string(node: Node | None, data: bytes) -> str:
    if node is None or node.type not in ("string", "template_string"):
        return ""
    return _text(node, data).strip().strip("'\"`")


def required_specifier(node: Node | None, data: bytes) -> str:
    """The specifier of a `require("x")` or `import("x")` call, awaited or not, or ""."""
    if node is not None and node.type == "await_expression":
        node = node.children[-1]
    if node is None or node.type != "call_expression":
        return ""
    function, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
    if function is None or arguments is None or _text(function, data).strip() not in ("require", "import"):
        return ""
    return next((found for c in arguments.children if (found := _string(c, data))), "")


def _read_nested(root: Node, data: bytes) -> list[str]:
    """Every module a file names in an import, a re-export, a `require` or an `import()`."""
    specifiers: list[str] = []
    nested = _NESTED_IMPORT.search(data) is not None  # walking every node takes a third of the scan
    stack = [root]
    while stack:
        node = stack.pop()
        if found := _named_module(node, data):
            specifiers.append(found)
            if node.type != "call_expression":
                continue
        if nested or node.parent is None or node.type == "import_statement":
            stack.extend(reversed(node.children))
    return specifiers


def _named_module(node: Node, data: bytes) -> str:
    if node.type in ("import_statement", "export_statement", "import_require_clause"):
        return _string(node.child_by_field_name("source"), data)
    return required_specifier(node, data) if node.type == "call_expression" else ""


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
    elif node.type in _DECLARATIONS:
        _read_require(node, data, module)
        _read_built(node, data, module)
    elif node.type in _CLASSES:
        _read_class(node, data, module)
    elif node.type in _NAMESPACES:
        _read_namespace(node, data, module)
    elif node.type == "expression_statement":
        if node.children[0].type in _NAMESPACES:
            _read_namespace(node.children[0], data, module)
        else:
            _read_module_exports(node.children[0], data, module)


def _read_module_exports(node: Node, data: bytes, module: _Module) -> None:
    """`module.exports = name`, also as `exports = module.exports = name`."""
    assigned = False
    while node.type == "assignment_expression":
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        assigned = assigned or _text(left, data) == "module.exports"
        if right is None:
            return
        node = right
    if not assigned:
        return
    if node.type != "object":
        module.whole = _text(node if node.type == "identifier" else node.child_by_field_name("name"), data)
        return
    for part in node.children:  # module.exports = { run, stop: halt, go() {} }
        if part.type == "spread_element":  # may hold any of the names before it
            module.object_methods.clear()
        if part.type == "method_definition" and not any(c.type in ("get", "set") for c in part.children):
            module.object_methods.add(_text(part.child_by_field_name("name"), data))
        if part.type == "shorthand_property_identifier":
            module.local_exports[_text(part, data)] = _text(part, data)
        elif part.type == "pair":
            value = part.child_by_field_name("value")
            local = _text(value, data) if value is not None and value.type == "identifier" else ""
            module.local_exports[_text(part.child_by_field_name("key"), data).strip("'\"")] = local


def _forget_replaced(data: bytes, module: _Module) -> None:
    """Drop the methods of `module.exports = { .. }` that another line of the file may replace."""
    if not module.object_methods:
        return
    if len(_EXPORTS_SET.findall(data)) > 1 or _EXPORTS_MIXED.search(data):
        module.object_methods.clear()
    for name, quoted in _EXPORT_SET.findall(data):
        module.object_methods.discard((name or quoted).decode("utf-8", errors="replace"))


def _read_class(node: Node, data: bytes, module: _Module) -> None:
    """`class X extends Y` and the names in its body. A parent that is not a plain name is unclear."""
    name = _text(node.child_by_field_name("name"), data)
    module.parents[name] = ""
    heritage = next((c for c in node.children if c.type == "class_heritage"), None)
    for part in heritage.named_children if heritage is not None else ():
        value = part.child_by_field_name("value") if part.type == "extends_clause" else part
        if value is not None and part.type not in ("implements_clause", "comment"):
            module.parents[name] = _text(value, data) if value.type in _PLAIN_NAMES else None
    body = node.child_by_field_name("body")
    module.members[name] = {
        _text(key, data).strip("[]'\"") for part in (body.named_children if body is not None else ())
        if (key := part.child_by_field_name("name") or part.child_by_field_name("property")) is not None
    }


def _read_namespace(node: Node, data: bytes, module: _Module) -> None:
    """The classes written directly in `namespace N { .. }`; `namespace N.M { .. }` counts for `N` without any."""
    name, body = node.child_by_field_name("name"), node.child_by_field_name("body")
    classes = module.namespaces.setdefault(_text(name, data).partition(".")[0], set())
    if name is None or name.type != "identifier" or body is None:
        return
    for part in body.named_children:
        inner = part.child_by_field_name("declaration") if part.type == "export_statement" else part
        if inner is not None and inner.type in _CLASSES:
            classes.add(_text(inner.child_by_field_name("name"), data))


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
        member = _NAMESPACE
        if value is not None and value.type == "member_expression":  # require("y").name
            member = _text(value.child_by_field_name("property"), data)
            value = value.child_by_field_name("object")
        specifier = required_specifier(value, data)
        if not specifier or target is None:
            continue
        if target.type == "identifier":
            module.imports[_text(target, data)] = _Import(specifier, member)
        if member != _NAMESPACE:
            continue
        for part in target.children if target.type == "object_pattern" else ():
            if part.type == "shorthand_property_identifier_pattern":
                name = _text(part, data)
                module.imports[name] = _Import(specifier, name)
            elif part.type == "pair_pattern":
                key, local = part.child_by_field_name("key"), part.child_by_field_name("value")
                if local.type == "identifier":
                    module.imports[_text(local, data)] = _Import(specifier, _text(key, data).strip("'\""))


def _read_built(node: Node, data: bytes, module: _Module) -> None:
    """`const x = new X()`. A `let` or `var` may hold something else later."""
    for declarator in (c for c in node.children if c.type == "variable_declarator"):
        name = _text(declarator.child_by_field_name("name"), data)
        module.values.add(name)
        built = _constructed(declarator.child_by_field_name("value"), data)
        if built and node.children[0].type == "const":
            module.built[name] = built


def _constructed(value: Node | None, data: bytes) -> str:
    """`X` of a `new X()`, or "". A class written in place has no name to look up."""
    made = value.child_by_field_name("constructor") if value is not None and value.type == "new_expression" else None
    return _text(made, data) if made is not None and made.type in _PLAIN_NAMES else ""


def _read_ambient(node: Node, data: bytes, module: _Module) -> None:
    """`export declare const x: X`: only a plain type name says what it is."""
    for declarator in (c for c in node.children if c.type == "variable_declarator"):
        typed = declarator.child_by_field_name("type")
        name = _text(declarator.child_by_field_name("name"), data)
        if typed is not None and typed.named_children[-1].type == "type_identifier":
            module.local_exports[name] = name
            module.typed.add(name)
            module.built[name] = _text(typed.named_children[-1], data)


def _read_export(node: Node, data: bytes, module: _Module) -> None:
    module.has_exports = True
    source = _string(node.child_by_field_name("source"), data)
    kinds = {c.type for c in node.children}
    for clause in node.children:
        _read_export_clause(clause, data, source, module)
    if "=" in kinds:  # export = x
        module.whole = next((_text(c, data) for c in node.children if c.type == "identifier"), "")
    if "*" in kinds and source:
        module.stars.append(source)
    value = node.child_by_field_name("value")
    if value is not None:  # export default x, or an object that only this name stands for
        module.local_exports["default"] = _text(value, data) if value.type == "identifier" else "default"
        if built := _constructed(value, data):
            module.built["default"] = built
    declaration = node.child_by_field_name("declaration")
    if declaration is not None:
        _read_exported_declaration(declaration, data, module)
        for name in _declared_names(declaration, data):
            module.local_exports["default" if "default" in kinds else name] = name


def _read_exported_declaration(declaration: Node, data: bytes, module: _Module) -> None:
    ambient = declaration.type == "ambient_declaration"
    for inner in declaration.named_children if ambient else [declaration]:
        if inner.type in _DECLARATIONS:
            (_read_ambient if ambient else _read_built)(inner, data, module)
        elif inner.type in _CLASSES:
            _read_class(inner, data, module)
        elif inner.type in _NAMESPACES:
            _read_namespace(inner, data, module)
            if ambient:
                module.typed.add(_text(inner.child_by_field_name("name"), data))


def _read_export_clause(clause: Node, data: bytes, source: str, module: _Module) -> None:
    if clause.type == "namespace_export":  # export * as x from "y"
        module.re_exports[_text(clause.children[-1], data).strip("'\"")] = _Import(source, _NAMESPACE)
    for name, exported in _pairs(clause, data, "export_specifier") if clause.type == "export_clause" else ():
        if source:
            module.re_exports[exported] = _Import(source, name)
        else:
            module.local_exports[exported] = name


def _declared_names(declaration: Node, data: bytes) -> Iterator[str]:
    if declaration.type == "ambient_declaration":  # export declare class X
        for inner in declaration.named_children:
            if inner.type not in _DECLARATIONS:  # see _read_ambient
                yield from _declared_names(inner, data)
        return
    if declaration.type == "import_alias":  # export import X = N.X
        yield _text(next((c for c in declaration.children if c.type == "identifier"), None), data)
        return
    if declaration.type in _DECLARATIONS:
        declarations = [c for c in declaration.children if c.type == "variable_declarator"]
    else:
        declarations = [declaration]
    for node in declarations:
        name = node.child_by_field_name("name")
        if name is not None and name.type in ("identifier", "type_identifier"):
            yield _text(name, data)
