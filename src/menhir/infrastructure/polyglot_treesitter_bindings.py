"""Name bindings a non-Python file's imports bring into scope.

Part of menhir.infrastructure.polyglot_treesitter; re-exported by that facade.

A `FileImports` says, per scope, which local name names which `ImportTarget`, which files'
top-level functions come into scope unqualified (`open_files`), and which package the file
declares. Import edges between files are extracted separately and do not depend on this model.
"""

from __future__ import annotations

from dataclasses import dataclass, field

Scope = tuple[str, ...]

# A bound name standing for the target file's default export (`import x from './m'`): the local
# name is not the name written there, and a file that has no default function or class binds
# nothing, so the local name never falls back to a definition that merely shares it.
DEFAULT_EXPORT = "\0default"


@dataclass(frozen=True)
class ImportTarget:
    """One definition a bound local name can name.

    `file` holds the definition and `name` is that name as written there. `name == ""` means the
    module itself: a Go package, a TS `* as ns`, or a Rust module leaf. `owner` is the class
    holding a statically imported member. `file == ""` is a definition outside the scanned files:
    the name is taken, so it never falls back to a local definition that shares it.
    """

    file: str
    name: str
    owner: str = ""


@dataclass
class FileImports:
    """What one file's import statements bind, per scope (`()` for every language but Rust).

    `top_level_types` names the Java/Kotlin type declarations at the file's top level; nested
    types are not included. `default_export` names the local function or class the file
    default-exports, `""` when its default export is anything else. `inner_types` names the types
    a TS/JS file declares below its top level.
    """

    names: dict[Scope, dict[str, set[ImportTarget]]] = field(default_factory=dict)
    open_files: dict[Scope, set[str]] = field(default_factory=dict)
    package: str = ""
    file_set: frozenset[str] = frozenset()
    parent_visible: set[Scope] = field(default_factory=set)
    class_fields: dict[str, dict[str, str]] = field(default_factory=dict)
    top_level_types: set[str] = field(default_factory=set)
    direct_files: dict[Scope, set[str]] = field(default_factory=dict)
    default_export: str = ""
    inner_types: frozenset[str] = frozenset()

    def bind(self, scope: Scope, local: str, target: ImportTarget) -> None:
        """Bind *local* in *scope* to *target*; several targets mean an ambiguous name."""
        if local:
            self.names.setdefault(scope, {}).setdefault(local, set()).add(target)

    def bind_external(self, scope: Scope, local: str) -> None:
        """Record that *local* names something no scanned file holds."""
        self.bind(scope, local, ImportTarget("", local))

    def open_file(self, scope: Scope, file: str, companion: bool = False) -> None:
        """Make *file*'s top-level functions visible unqualified in *scope*.

        *companion* opens a header's implementation source, reached only through that header: a
        direct include of the same file in this scope, in either order, takes that mark away.
        """
        if not file:
            return
        self.open_files.setdefault(scope, set()).add(file)
        if not companion:
            self.direct_files.setdefault(scope, set()).add(file)

    def targets(self, scope: Scope, local: str) -> set[ImportTarget]:
        return self.names.get(scope, {}).get(local, set())

    def type_targets(self, name: str) -> set[ImportTarget]:
        """What a written type name is imported from. One also declared in an inner scope could be
        either type, so it counts as outside the scanned files."""
        targets = self.targets((), name)
        return {ImportTarget("", name)} if targets and name in self.inner_types else targets

    def open_in(self, scope: Scope, companion_only: bool = False) -> set[str]:
        """The files opened in *scope*; *companion_only* keeps those reached through a header."""
        files = self.open_files.get(scope, set())
        if not companion_only:
            return files
        return files - self.direct_files.get(scope, set())

    def expose_parent(self, scope: Scope) -> None:
        """Make the enclosing module scope visible from *scope* (`use super::*`)."""
        self.parent_visible.add(scope)

    def parent_is_visible(self, scope: Scope) -> bool:
        return scope in self.parent_visible
