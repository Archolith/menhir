"""Normalization of a todo's author-declared ``code_ref`` into locations.

A ``code_ref`` is free text an author typed. Real values are not uniform: some
are workspace-relative (``projects/archolith/menhir/src/...``), some are
project-relative (``src/menhir/...``), some carry a line or a symbol, some name
several files in one string, and some are prose that is not a location at all.

Multi-path refs are genuine cardinality, not ambiguity, so this module returns a
*list* of locations preserving the author's ordering. Each location resolves or
fails independently -- one segment may normalize cleanly while another stays
unresolved, and both are retained.

Nothing here guesses. A segment that cannot be normalized is returned with
``resolution_status='unresolved'`` and a reason, never with a fabricated path.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from menhir.domain.namespace import DEFAULT_NAMESPACE

#: Bumped when the normalization rules change, so a re-run can tell already
#: migrated locations from ones produced by older rules.
LOCATION_SCHEMA_VERSION = 2

#: Shared todo silo. Lives here rather than in the repository so consumers that
#: read todos structurally (blast radius) can apply the same visibility rule
#: without importing the repository and creating a cycle.
#: Alias of the canonical namespace constant (CF-76). Kept so the public name
#: "DEFAULT_TODO_NAMESPACE" still resolves as this module's public surface; the
#: value is single-sourced in domain.namespace.
DEFAULT_TODO_NAMESPACE = DEFAULT_NAMESPACE

#: Author-declared segments are separated by comma, semicolon, or " + ".
_SEGMENT_SPLIT = re.compile(r"\s*[;,]\s*|\s+\+\s+")

#: Workspace layout is projects/<org>/<project>[/<path>].
_WORKSPACE_PREFIX = re.compile(r"^projects/[^/]+/([^/]+)(?:/(.+))?$")

#: A drive-letter absolute Windows path.
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[\\/]")


def _is_absolute_path(text: str) -> bool:
    """True for Windows drive-letter, UNC (//server/...), or POSIX (/...) absolute paths."""
    return bool(_WINDOWS_ABSOLUTE.match(text)) or text.startswith("/")


def _strip_workspace_marker(text: str, workspace_marker: str | None) -> str:
    """Strip up to a segment-aligned workspace_marker; never match mid-segment."""
    if not workspace_marker:
        return text
    marker_body = _normalize_separators(workspace_marker).strip("/")
    if not marker_body:
        return text
    needle = f"/{marker_body}/"
    idx = text.find(needle)
    if idx != -1:
        return text[idx + len(needle):]
    return text

#: The pure domain layer does not know where any operator's workspace lives, so an
#: absolute Windows path is only trimmed when the caller supplies ``workspace_marker``
#: (see ``menhir.infrastructure.paths.default_workspace_marker``). Without one, an
#: absolute path is rejected as ``absolute_path_outside_workspace``.
DEFAULT_WORKSPACE_MARKER: str | None = None

#: Trailing ":123", ":123-456", ":name", or "::name".
_LINE_RANGE = re.compile(r"^(?P<path>.+?):(?P<start>\d+)-(?P<end>\d+)$")
_LINE_ONLY = re.compile(r"^(?P<path>.+?):(?P<start>\d+)$")
_DOUBLE_COLON_SYMBOL = re.compile(r"^(?P<path>.+?)::(?P<symbol>[^:]+)$")
_SINGLE_COLON_SYMBOL = re.compile(r"^(?P<path>.+?\.[A-Za-z0-9]{1,6}):(?P<symbol>\D.*)$")

#: A path segment looks like a file when it carries an extension.
_HAS_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,6}$")

#: Prose markers -- a declaration containing these is commentary, not a location.
_PROSE_MARKERS = (" - ", " needs ", "(", ")", "@")


@dataclass(frozen=True)
class ParsedLocation:
    """One normalized location declared by a todo author."""

    ordinal: int
    raw_segment: str
    project: str | None = None
    path: str | None = None
    kind: str = "unknown"          # file | directory | symbol | unknown
    line_start: int | None = None
    line_end: int | None = None
    symbol: str | None = None
    resolution_status: str = "unresolved"   # resolved | unresolved
    unresolved_reason: str | None = None
    schema_version: int = LOCATION_SCHEMA_VERSION

    def as_properties(self) -> dict[str, object]:
        """Flat property map for the :TodoLocation node."""
        return {
            "ordinal": self.ordinal,
            "raw_segment": self.raw_segment,
            "project": self.project,
            "path": self.path,
            "kind": self.kind,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "symbol": self.symbol,
            "resolution_status": self.resolution_status,
            "unresolved_reason": self.unresolved_reason,
            "schema_version": self.schema_version,
        }


def _normalize_separators(raw: str) -> str:
    return raw.replace("\\", "/")


def _escapes_root(path: str) -> bool:
    """True when '..' segments walk above the repository root."""
    depth = 0
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            depth -= 1
            if depth < 0:
                return True
        else:
            depth += 1
    return False


def _collapse(path: str) -> str:
    out: list[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if out:
                out.pop()
            continue
        out.append(part)
    return "/".join(out)


def _split_trailing(segment: str) -> tuple[str, int | None, int | None, str | None]:
    """Peel a trailing line number, line range, or symbol off a path."""
    m = _LINE_RANGE.match(segment)
    if m:
        return m.group("path"), int(m.group("start")), int(m.group("end")), None
    m = _LINE_ONLY.match(segment)
    if m:
        return m.group("path"), int(m.group("start")), None, None
    m = _DOUBLE_COLON_SYMBOL.match(segment)
    if m:
        return m.group("path"), None, None, m.group("symbol").strip()
    m = _SINGLE_COLON_SYMBOL.match(segment)
    if m:
        return m.group("path"), None, None, m.group("symbol").strip()
    return segment, None, None, None


def _workspace_name_is_project_root(
    name: str,
    *,
    trailing_slash: bool,
    has_suffix: bool,
    known_projects: frozenset[str] | None,
    explicit_project: str | None,
) -> bool:
    """True when ``projects/<org>/<name>`` with nothing after ``name`` names a project root.

    A two-segment ``projects/<org>/<name>`` ref is a project root only when the
    author made it unambiguous: the original segment ended with a slash or
    backslash, ``name`` is a known project, or ``name`` equals the explicit
    ``structure_project``. A ref carrying a line, range, or symbol suffix is never
    a project root, and an unknown bare name is never guessed from its extension
    (real projects are named ``archolith.dev``, ``yawn.bot``).
    """
    if has_suffix:
        return False
    if trailing_slash:
        return True
    if known_projects and name in known_projects:
        return True
    return bool(explicit_project) and name == explicit_project


def _strip_project(
    path: str,
    known_projects: frozenset[str] | None,
    *,
    explicit_project: str | None = None,
    trailing_slash: bool = False,
    has_suffix: bool = False,
) -> tuple[str | None, str]:
    """Split a leading project identifier off a path, if one is present.

    Handles the workspace layout (``projects/<org>/<project>/<path>``) and the
    bare form (``<project>/<path>``) when the leading segment is a project the
    structure graph actually knows about. Guessing is deliberately avoided: an
    unrecognized leading segment is left as part of the path.

    A two-segment ``projects/<org>/<name>`` ref names a project root only when
    ``_workspace_name_is_project_root`` accepts it; otherwise the whole path is
    left as is (no parsed project) and the bare ``<project>/<path>`` logic may
    then run on it as before. A ref with a path after the project
    (``projects/<org>/<project>/<path>``) is always split.
    """
    m = _WORKSPACE_PREFIX.match(path)
    if m:
        group2 = m.group(2)
        if group2:
            return m.group(1), group2
        if _workspace_name_is_project_root(
            m.group(1),
            trailing_slash=trailing_slash,
            has_suffix=has_suffix,
            known_projects=known_projects,
            explicit_project=explicit_project,
        ):
            return m.group(1), "."
    if known_projects:
        head, _, rest = path.partition("/")
        if rest and head in known_projects:
            return head, rest
    return None, path


def _looks_like_prose(segment: str) -> bool:
    if any(marker in segment for marker in _PROSE_MARKERS):
        return True
    # A bare sentence: several words and no path separator or extension.
    return "/" not in segment and not _HAS_EXTENSION.search(segment) and segment.count(" ") >= 2


def _parse_segment(
    raw_segment: str,
    ordinal: int,
    *,
    explicit_project: str | None,
    known_projects: frozenset[str] | None,
    workspace_marker: str | None,
) -> ParsedLocation:
    segment = raw_segment.strip()
    if not segment:
        return ParsedLocation(ordinal, raw_segment, unresolved_reason="empty")

    if _looks_like_prose(segment):
        return ParsedLocation(ordinal, raw_segment, unresolved_reason="not_a_path")

    text = _normalize_separators(segment)

    if _is_absolute_path(text):
        # Keep only the part below the workspace root; anything else is
        # machine-specific and not portable into the graph. An empty/None marker
        # means "do not strip a workspace root", so an absolute path then keeps
        # the outside-workspace rejection below.
        text = _strip_workspace_marker(text, workspace_marker)
        if _is_absolute_path(text):
            return ParsedLocation(ordinal, raw_segment, unresolved_reason="absolute_path_outside_workspace")

    path_part, line_start, line_end, symbol = _split_trailing(text)

    # A line/range/symbol suffix means the ref points at a file, never a bare
    # project root. Compute this from _split_trailing's result BEFORE any invalid
    # line values are cleared, so ``projects/archolith/menhir:0`` with ``menhir``
    # known is not treated as a project root.
    has_suffix = line_start is not None or line_end is not None or symbol is not None

    # Zero or reversed line numbers keep the file reference: resolve normally but
    # drop the unusable line values and flag why. This is not an early rejection,
    # so escape/absolute/conflict/prose reasons still win.
    invalid_line_range = (
        (line_start is not None and line_start < 1)
        or (line_end is not None and (line_end < 1 or (line_start is not None and line_end < line_start)))
    )
    if invalid_line_range:
        line_start = None
        line_end = None

    if _escapes_root(path_part):
        return ParsedLocation(ordinal, raw_segment, unresolved_reason="path_escapes_root")

    path_part = _collapse(path_part)
    if not path_part:
        return ParsedLocation(ordinal, raw_segment, unresolved_reason="empty_after_normalization")

    trailing_slash = segment.endswith("/") or segment.endswith("\\")
    parsed_project, path = _strip_project(
        path_part,
        known_projects,
        explicit_project=explicit_project,
        trailing_slash=trailing_slash,
        has_suffix=has_suffix,
    )

    # A3 precedence: explicit structure_project wins; a conflict is unresolved,
    # never silently normalized to one side.
    if explicit_project and parsed_project and explicit_project != parsed_project:
        return ParsedLocation(
            ordinal,
            raw_segment,
            project=None,
            path=path,
            unresolved_reason="project_conflict",
        )
    project = explicit_project or parsed_project

    if symbol:
        kind = "symbol"
    elif trailing_slash or not _HAS_EXTENSION.search(path):
        kind = "directory"
    else:
        kind = "file"

    return ParsedLocation(
        ordinal=ordinal,
        raw_segment=raw_segment,
        project=project,
        path=path,
        kind=kind,
        line_start=line_start,
        line_end=line_end,
        symbol=symbol,
        resolution_status="resolved",
        unresolved_reason="invalid_line_range" if invalid_line_range else None,
    )


def parse_code_ref(
    code_ref: str | None,
    *,
    structure_project: str | None = None,
    known_projects: frozenset[str] | None = None,
    workspace_marker: str | None = DEFAULT_WORKSPACE_MARKER,
) -> list[ParsedLocation]:
    """Normalize a ``code_ref`` into zero or more locations.

    ``structure_project`` is the author's explicit declaration and takes
    precedence over any project parsed out of the path. ``known_projects``
    lets a bare ``<project>/<path>`` form be recognized without guessing.
    ``workspace_marker`` is the workspace root segment (for example ``/work/``)
    used to trim an absolute Windows path down to its portable remainder. It is
    ``None`` by default: the domain layer does not read the environment, so
    infrastructure callers pass ``paths.default_workspace_marker()``.

    Ordering is the author's; ``ordinal`` preserves it. Exact duplicate
    normalized locations collapse to the first occurrence.
    """
    if not code_ref or not code_ref.strip():
        return []

    segments = [s for s in _SEGMENT_SPLIT.split(code_ref) if s and s.strip()]
    locations: list[ParsedLocation] = []
    seen: set[tuple] = set()

    for raw in segments:
        loc = _parse_segment(
            raw,
            len(locations),
            explicit_project=structure_project,
            known_projects=known_projects,
            workspace_marker=workspace_marker,
        )
        key = (loc.project, loc.path, loc.line_start, loc.line_end, loc.symbol, loc.resolution_status)
        if loc.resolution_status == "resolved" and key in seen:
            continue
        seen.add(key)
        locations.append(loc)

    return locations


def code_ref_file_predicate(
    file_alias: str, path_expr: str, *, suffix_expr: str | None = None
) -> str:
    """Return the anchored Cypher predicate matching a structural file to a code_ref path.

    Shared by the Neo4j and Falkor todo write paths so bare-filename matching stays
    anchored on a real path boundary: the bare ``ENDS WITH`` form this replaces
    matched any path suffix, so a ref of ``utils.py`` also matched ``my_utils.py`` and
    ``test_utils.py``. ``suffix_expr`` overrides the default ``'/' + path_expr`` for an
    engine whose text join is bounded (FalkorDB passes its ``join_text``).
    """
    suffix = suffix_expr if suffix_expr is not None else f"'/' + {path_expr}"
    return (
        "(\n"
        f"    {file_alias}.structure_path = {path_expr}\n"
        f"    OR (NOT {path_expr} CONTAINS '/' AND "
        f"{file_alias}.structure_path ENDS WITH ({suffix}))\n"
        ")"
    )


#: The relations a memory may declare against a todo, and their edge types. THE single
#: definition: `TodoRepository._TODO_LINK_RELATIONS` reads it as the injection whitelist,
#: and the `link_memory_to_todo` MCP tool reads its keys to validate the argument. Both
#: sites previously hand-wrote the pair -- they agreed, and nothing kept them agreeing,
#: which is the CF-150 finding this module's other shared constants exist to avoid.
#:
#: Lifecycle relations (RESOLVES_TODO / REOPENS_TODO) are deliberately NOT here: they
#: exist only as the evidence half of resolve_todo / reopen_todo, which move status and
#: edge together, so a bare link call must never be able to name one.
TODO_LINK_RELATIONS: dict[str, str] = {
    "mentions": "MENTIONS_TODO",
    "addresses": "ADDRESSES_TODO",
}
