"""Registry validation, scope lookup and baseline proposals (P1).

The registry lives under ``.agent/audit/``: a taxonomy of audit codes, one
JSON unit per review responsibility, a temporary baseline of unassigned
source paths and a history of retired unit IDs. Parent subsection IDs are
owned by ``.agent/work-sections.md`` and are read, never duplicated, here.

Validation is strict and offline: duplicate JSON keys, unexpected fields,
unknown schema versions, unresolvable paths/tests/symbols, duplicate owners
and denominator gaps are diagnostics. Source code is inspected with ``ast``
only; nothing under review is ever imported.
"""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from .inventory import (
    SOURCE_PREFIX,
    SYMLINK_MODE,
    GitEvidenceError,
    Inventory,
    prefetch_tracked,
    read_tracked_text,
)

TAXONOMY_PATH = ".agent/audit/taxonomy.json"
BASELINE_PATH = ".agent/audit/baseline.json"
HISTORY_PATH = ".agent/audit/history.json"
UNITS_PREFIX = ".agent/audit/units/"
WORK_SECTIONS_PATH = ".agent/work-sections.md"
DEFAULT_BASELINE_REASON = "Unassigned pending subsection mapping (P5)."

UNIT_ID_RE = re.compile(r"^S\d+\.\d+\.\d+$")
PARENT_RE = re.compile(r"^S\d+\.\d+$")
AUDIT_CODE_RE = re.compile(r"^[AX]\d{2}$")
E_PATH_RE = re.compile(r"^E\d{2}$")
INVARIANT_ID_RE = re.compile(r"^I\d+$")
SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")
RISKS = ("high", "medium", "low")

UNIT_FIELDS = frozenset(
    {
        "schema", "id", "title", "responsibility", "parent", "risk", "owns",
        "watches", "entry_points", "tests", "tests_reason", "invariants",
        "audits", "related", "exclusions",
    }
)
UNIT_REQUIRED = UNIT_FIELDS - {"tests_reason"}
TAXONOMY_FIELDS = frozenset({"schema", "audits", "reachability", "end_to_end_paths"})
BASELINE_FIELDS = frozenset({"schema", "base_ref", "entries"})
HISTORY_FIELDS = frozenset({"schema", "retired"})


@dataclass(frozen=True)
class Diagnostic:
    file: str
    id: str
    value: str
    action: str

    def line(self) -> str:
        return f"{self.file}: [{self.id}] {self.value} -> {self.action}"

    def payload(self) -> dict[str, str]:
        return {"action": self.action, "file": self.file, "id": self.id, "value": self.value}


@dataclass
class RegistryData:
    taxonomy: object = None
    baseline: object = None
    history: object = None
    parents: list[str] = field(default_factory=list)
    parent_diags: list[Diagnostic] = field(default_factory=list)
    load_diags: list[Diagnostic] = field(default_factory=list)
    unit_files: list[tuple[str, object]] = field(default_factory=list)
    units_by_id: dict[str, dict[str, object]] = field(default_factory=dict)


class _DuplicateKey(ValueError):
    pass


def _strict_loads(text: str) -> object:
    def hook(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise _DuplicateKey(f"duplicate key: {key}")
            result[key] = value
        return result

    return json.loads(text, object_pairs_hook=hook)


def _diag(diags: list[Diagnostic], file: str, ident: str, value: object, action: str) -> None:
    diags.append(Diagnostic(file=file, id=ident or "-", value=str(value), action=action))


def _check_fields(
    diags: list[Diagnostic], file: str, ident: str, obj: dict[str, object],
    allowed: frozenset[str], required: frozenset[str],
) -> None:
    for key in sorted(obj):
        if key not in allowed:
            _diag(diags, file, ident, key, "Remove unexpected field (schema allows only the documented fields)")
    for key in sorted(required):
        if key not in obj:
            _diag(diags, file, ident, key, "Add the required field")


def _check_schema(diags: list[Diagnostic], file: str, ident: str, obj: dict[str, object]) -> None:
    if "schema" in obj and not (type(obj["schema"]) is int and obj["schema"] == 1):
        _diag(diags, file, ident, obj["schema"], "Set schema to 1; unknown schema versions are rejected")


def _is_nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _path_format_reason(value: object, *, suffix: str | None = None, prefix: str | None = None) -> str | None:
    if not isinstance(value, str) or not value:
        return "path must be a nonempty string"
    if "\\" in value:
        return "path must use forward slashes, not Windows separators"
    if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        return "path must be repository-relative, not absolute"
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return "path must not contain empty, '.' or '..' components"
    if any(char in value for char in "*?[]"):
        return "path must be an exact path, not a glob or directory catchall"
    if suffix is not None and not value.endswith(suffix):
        return f"path must end with {suffix}"
    if prefix is not None and not value.startswith(prefix):
        return f"path must be under {prefix}"
    return None


def _is_missing_on_disk(inventory: Inventory, rel_path: str) -> bool:
    """Tracked in the index but deleted from the working tree (local runs only)."""
    return (
        inventory.ref is None
        and rel_path in inventory.tracked
        and not (inventory.root / Path(rel_path)).exists()
    )


def _string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _parse_parents(text: str) -> tuple[list[str], list[Diagnostic]]:
    parents: list[str] = []
    diags: list[Diagnostic] = []
    for line in text.splitlines():
        match = re.match(r"^###\s+(.+?)\s*$", line)
        if not match:
            continue
        rest = match.group(1)
        id_match = re.match(r"^(S\d+\.\d+)\b", rest)
        if id_match:
            parents.append(id_match.group(1))
        elif rest.startswith("S"):
            _diag(diags, WORK_SECTIONS_PATH, "-", rest, "Fix the subsection heading to '### Sx.y Title' or remove the S-prefixed heading")
    seen: set[str] = set()
    for parent in parents:
        if parent in seen:
            _diag(diags, WORK_SECTIONS_PATH, parent, parent, "Remove the duplicate subsection heading; parent IDs must be unique")
        seen.add(parent)
    return parents, diags


def load_registry(inventory: Inventory) -> RegistryData:
    """Load every registry file from the tracked snapshot.

    Missing tracked files raise :class:`GitEvidenceError` (exit 2). Malformed
    JSON is collected as a load diagnostic (exit 1 at the CLI) so one bad file
    does not hide the others.
    """
    data = RegistryData()
    for rel in (TAXONOMY_PATH, BASELINE_PATH, HISTORY_PATH, WORK_SECTIONS_PATH):
        if rel not in inventory.tracked:
            raise GitEvidenceError(
                f"missing tracked registry file: {rel} (stage the new audit files before validating)"
            )

    def load_json(rel: str) -> object:
        text = read_tracked_text(inventory, rel)
        try:
            return _strict_loads(text)
        except (ValueError, json.JSONDecodeError) as exc:
            _diag(data.load_diags, rel, "-", exc, "Fix the JSON file (duplicate keys and syntax errors are rejected)")
            return None

    unit_paths = sorted(
        path for path in inventory.tracked
        if path.startswith(UNITS_PREFIX) and path.endswith(".json")
    )
    prefetch_tracked(inventory, [TAXONOMY_PATH, BASELINE_PATH, HISTORY_PATH, WORK_SECTIONS_PATH, *unit_paths])
    data.taxonomy = load_json(TAXONOMY_PATH)
    data.baseline = load_json(BASELINE_PATH)
    data.history = load_json(HISTORY_PATH)
    data.parents, data.parent_diags = _parse_parents(read_tracked_text(inventory, WORK_SECTIONS_PATH))

    for rel in unit_paths:
        text = read_tracked_text(inventory, rel)
        try:
            obj: object = _strict_loads(text)
        except (ValueError, json.JSONDecodeError) as exc:
            _diag(data.load_diags, rel, "-", exc, "Fix the JSON file (duplicate keys and syntax errors are rejected)")
            obj = None
        data.unit_files.append((rel, obj))
        if isinstance(obj, dict) and isinstance(obj.get("id"), str):
            data.units_by_id[obj["id"]] = obj
    return data


def _collect_symbols(text: str) -> set[str]:
    tree = ast.parse(text)
    symbols: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.add(node.name)
        elif isinstance(node, ast.ClassDef):
            symbols.add(node.name)
            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    symbols.add(f"{node.name}.{child.name}")
    return symbols


def _validate_taxonomy(data: RegistryData, diags: list[Diagnostic]) -> set[str]:
    obj = data.taxonomy
    if obj is None:
        return set()
    if not isinstance(obj, dict):
        _diag(diags, TAXONOMY_PATH, "-", type(obj).__name__, "Taxonomy must be a JSON object")
        return set()
    _check_fields(diags, TAXONOMY_PATH, "-", obj, TAXONOMY_FIELDS, TAXONOMY_FIELDS)
    _check_schema(diags, TAXONOMY_PATH, "-", obj)
    codes: set[str] = set()
    audits = obj.get("audits")
    if not isinstance(audits, list) or not audits:
        _diag(diags, TAXONOMY_PATH, "-", "audits", "Define a nonempty audits list")
    else:
        for item in audits:
            if not isinstance(item, dict):
                _diag(diags, TAXONOMY_PATH, "-", item, "Each audit must be an object with code and name")
                continue
            _check_fields(diags, TAXONOMY_PATH, "-", item, frozenset({"code", "name", "description"}), frozenset({"code", "name"}))
            code = item.get("code")
            if not isinstance(code, str) or not AUDIT_CODE_RE.match(code):
                _diag(diags, TAXONOMY_PATH, "-", code, "Audit code must match Axx or Xxx (for example A01 or X01)")
            elif code in codes:
                _diag(diags, TAXONOMY_PATH, code, code, "Remove the duplicate audit code")
            else:
                codes.add(code)
            if not _is_nonempty_str(item.get("name")):
                _diag(diags, TAXONOMY_PATH, str(code), code, "Give every audit a nonempty name")
    reach = obj.get("reachability")
    if not isinstance(reach, list) or not reach:
        _diag(diags, TAXONOMY_PATH, "-", "reachability", "Define a nonempty reachability values list")
    else:
        seen_reach: set[str] = set()
        for value in reach:
            if not isinstance(value, str) or not re.match(r"^[A-Z][A-Z_]*$", value):
                _diag(diags, TAXONOMY_PATH, "-", value, "Reachability values must be UPPER_SNAKE_CASE strings")
            elif value in seen_reach:
                _diag(diags, TAXONOMY_PATH, value, value, "Remove the duplicate reachability value")
            else:
                seen_reach.add(value)
    paths = obj.get("end_to_end_paths")
    if not isinstance(paths, list):
        _diag(diags, TAXONOMY_PATH, "-", "end_to_end_paths", "Define an end_to_end_paths list (empty until mapped)")
    else:
        seen_e: set[str] = set()
        for item in paths:
            if not isinstance(item, dict):
                _diag(diags, TAXONOMY_PATH, "-", item, "Each end-to-end path must be an object")
                continue
            _check_fields(
                diags, TAXONOMY_PATH, "-", item,
                frozenset({"id", "trace", "challenge", "units"}),
                frozenset({"id", "trace", "challenge", "units"}),
            )
            eid = item.get("id")
            if not isinstance(eid, str) or not E_PATH_RE.match(eid):
                _diag(diags, TAXONOMY_PATH, "-", eid, "End-to-end path ID must match Exx (for example E01)")
            elif eid in seen_e:
                _diag(diags, TAXONOMY_PATH, eid, eid, "Remove the duplicate end-to-end path ID")
            else:
                seen_e.add(eid)
            for field_name in ("trace", "challenge"):
                if not _is_nonempty_str(item.get(field_name)):
                    _diag(diags, TAXONOMY_PATH, str(eid), field_name, f"Give the end-to-end path a nonempty {field_name}")
            for unit_id in _string_list(item.get("units")):
                if not UNIT_ID_RE.match(unit_id):
                    _diag(diags, TAXONOMY_PATH, str(eid), unit_id, "Participating units must be unit IDs such as S1.3.5")
    return codes


def _baseline_entries(data: RegistryData, diags: list[Diagnostic] | None) -> list[tuple[str, str]]:
    obj = data.baseline
    entries: list[tuple[str, str]] = []
    if not isinstance(obj, dict):
        return entries
    raw = obj.get("entries")
    if not isinstance(raw, list):
        return entries
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            reason = item["reason"] if isinstance(item.get("reason"), str) else ""
            entries.append((item["path"], reason))
    return entries


def _validate_baseline(data: RegistryData, diags: list[Diagnostic], source_set: set[str]) -> list[str]:
    obj = data.baseline
    if obj is None:
        return []
    if not isinstance(obj, dict):
        _diag(diags, BASELINE_PATH, "-", type(obj).__name__, "Baseline must be a JSON object")
        return []
    _check_fields(diags, BASELINE_PATH, "-", obj, BASELINE_FIELDS, BASELINE_FIELDS)
    _check_schema(diags, BASELINE_PATH, "-", obj)
    base_ref = obj.get("base_ref")
    if not isinstance(base_ref, str) or not re.match(r"^[0-9a-f]{40}$", base_ref):
        _diag(diags, BASELINE_PATH, "-", base_ref, "Set base_ref to the full 40-hex SHA of the audited base commit")
    paths: list[str] = []
    raw = obj.get("entries")
    if not isinstance(raw, list):
        _diag(diags, BASELINE_PATH, "-", "entries", "Define an entries list")
        return paths
    for item in raw:
        if not isinstance(item, dict):
            _diag(diags, BASELINE_PATH, "-", item, "Each baseline entry must be an object with path and reason")
            continue
        _check_fields(diags, BASELINE_PATH, "-", item, frozenset({"path", "reason"}), frozenset({"path", "reason"}))
        path = item.get("path")
        reason = _path_format_reason(path, suffix=".py", prefix=SOURCE_PREFIX)
        if reason:
            _diag(diags, BASELINE_PATH, "-", path, f"Fix the baseline path: {reason}")
        if not _is_nonempty_str(item.get("reason")):
            _diag(diags, BASELINE_PATH, str(path), path, "Give every baseline entry a nonempty reason")
        if isinstance(path, str):
            paths.append(path)
    if paths != sorted(paths):
        _diag(diags, BASELINE_PATH, "-", "entries", "Sort baseline entries by path and re-run baseline-proposal to review the diff")
    seen: set[str] = set()
    for path in paths:
        if path in seen:
            _diag(diags, BASELINE_PATH, "-", path, "Remove the duplicate baseline entry")
        seen.add(path)
        if path not in source_set and _path_format_reason(path, suffix=".py", prefix=SOURCE_PREFIX) is None:
            _diag(diags, BASELINE_PATH, "-", path, "Remove this stale baseline entry; the path is not in the tracked source inventory (see baseline-proposal)")
    return paths


def _retired_ids(data: RegistryData) -> set[str]:
    obj = data.history
    retired: set[str] = set()
    if isinstance(obj, dict) and isinstance(obj.get("retired"), list):
        for item in obj["retired"]:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                retired.add(item["id"])
    return retired


def _validate_history(data: RegistryData, diags: list[Diagnostic], live_ids: set[str]) -> None:
    obj = data.history
    if obj is None:
        return
    if not isinstance(obj, dict):
        _diag(diags, HISTORY_PATH, "-", type(obj).__name__, "History must be a JSON object")
        return
    _check_fields(diags, HISTORY_PATH, "-", obj, HISTORY_FIELDS, HISTORY_FIELDS)
    _check_schema(diags, HISTORY_PATH, "-", obj)
    raw = obj.get("retired")
    if not isinstance(raw, list):
        _diag(diags, HISTORY_PATH, "-", "retired", "Define a retired list (empty until a unit is retired)")
        return
    retired_ids = _retired_ids(data)
    graph: dict[str, list[str]] = {}
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            _diag(diags, HISTORY_PATH, "-", item, "Each retired entry must be an object")
            continue
        _check_fields(
            diags, HISTORY_PATH, "-", item,
            frozenset({"id", "last_parent", "reason", "successors"}),
            frozenset({"id", "last_parent", "reason", "successors"}),
        )
        rid = item.get("id")
        if not isinstance(rid, str) or not UNIT_ID_RE.match(rid):
            _diag(diags, HISTORY_PATH, "-", rid, "Retired unit ID must match Sx.y.z")
            continue
        if rid in seen:
            _diag(diags, HISTORY_PATH, rid, rid, "Remove the duplicate retired unit ID")
        seen.add(rid)
        if rid in live_ids:
            _diag(diags, HISTORY_PATH, rid, rid, "Retired IDs must not be reused by a live unit; remove the live unit or the history entry")
        last_parent = item.get("last_parent")
        if not isinstance(last_parent, str) or not PARENT_RE.match(last_parent):
            _diag(diags, HISTORY_PATH, rid, last_parent, "last_parent must match Sx.y")
        if not _is_nonempty_str(item.get("reason")):
            _diag(diags, HISTORY_PATH, rid, rid, "Give every retired entry a nonempty reason")
        successors = item.get("successors")
        if not isinstance(successors, list):
            _diag(diags, HISTORY_PATH, rid, "successors", "successors must be a list of unit IDs")
            continue
        cleaned: list[str] = []
        for successor in successors:
            if not isinstance(successor, str) or not UNIT_ID_RE.match(successor):
                _diag(diags, HISTORY_PATH, rid, successor, "Successors must be unit IDs such as S1.3.6")
            elif successor == rid:
                _diag(diags, HISTORY_PATH, rid, successor, "A retired unit must not succeed itself")
            elif successor not in live_ids and successor not in retired_ids:
                _diag(diags, HISTORY_PATH, rid, successor, "Successor must be a live or retired unit ID; create the successor unit first")
            else:
                cleaned.append(successor)
        if len(cleaned) != len(set(cleaned)):
            _diag(diags, HISTORY_PATH, rid, rid, "Remove duplicate successors")
        graph[rid] = cleaned
    # Cycle check over retired -> retired successor edges.
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            if nxt not in graph:
                continue
            if state.get(nxt) == 1:
                cycle = stack[stack.index(nxt):] + [nxt]
                _diag(diags, HISTORY_PATH, node, "->".join(cycle), "Break the successor cycle; retired IDs form a DAG")
            elif state.get(nxt, 0) == 0:
                visit(nxt)
        stack.pop()
        state[node] = 2

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            visit(node)


def validate_registry(inventory: Inventory) -> list[Diagnostic]:
    """Validate the whole registry against one inventory snapshot."""
    data = load_registry(inventory)
    diags: list[Diagnostic] = list(data.load_diags) + list(data.parent_diags)
    source_set = set(inventory.source_python())
    parents_set = set(data.parents)
    audit_codes = _validate_taxonomy(data, diags)
    baseline_paths = _validate_baseline(data, diags, source_set)

    if not data.unit_files:
        _diag(diags, UNITS_PREFIX, "-", UNITS_PREFIX, "Seed at least one unit file under .agent/audit/units/")

    symbol_cache: dict[str, set[str] | None] = {}
    owned_by_path: dict[str, list[str]] = {}
    live_ids: set[str] = set()

    for rel, obj in data.unit_files:
        stem = rel[len(UNITS_PREFIX):-len(".json")]
        if obj is None:
            continue
        if not isinstance(obj, dict):
            _diag(diags, rel, stem, type(obj).__name__, "Unit file must be a JSON object")
            continue
        raw_id = obj.get("id") if isinstance(obj.get("id"), str) else stem
        ident = str(raw_id)
        _check_fields(diags, rel, ident, obj, UNIT_FIELDS, UNIT_REQUIRED)
        _check_schema(diags, rel, ident, obj)
        if isinstance(obj.get("id"), str):
            live_ids.add(obj["id"])
        uid = obj.get("id")
        if not isinstance(uid, str) or not UNIT_ID_RE.match(uid):
            _diag(diags, rel, ident, uid, "Unit ID must match Sx.y.z and the filename must be <id>.json")
            uid_str = stem
        else:
            uid_str = uid
            if stem != uid:
                _diag(diags, rel, uid, stem, "Rename the file so the filename matches the unit ID exactly")
        parent = obj.get("parent")
        derived_parent = uid_str.rsplit(".", 1)[0] if UNIT_ID_RE.match(uid_str) else None
        if not isinstance(parent, str) or not PARENT_RE.match(parent):
            _diag(diags, rel, ident, parent, "parent must match Sx.y")
        elif derived_parent is not None and parent != derived_parent:
            _diag(diags, rel, ident, parent, f"parent must be the ID prefix {derived_parent}")
        elif parent not in parents_set:
            _diag(diags, rel, ident, parent, f"Add a ### {parent} subsection to .agent/work-sections.md or fix the parent")
        for field_name in ("title", "responsibility"):
            if not _is_nonempty_str(obj.get(field_name)):
                _diag(diags, rel, ident, field_name, f"Give the unit a nonempty {field_name}")
        if obj.get("risk") not in RISKS:
            _diag(diags, rel, ident, obj.get("risk"), "risk must be one of high, medium, low")

        owns = obj.get("owns") if isinstance(obj.get("owns"), list) else None
        watches = obj.get("watches") if isinstance(obj.get("watches"), list) else None
        if owns is None:
            _diag(diags, rel, ident, "owns", "owns must be a list of exact source paths")
            owns = []
        if watches is None:
            _diag(diags, rel, ident, "watches", "watches must be a list of exact source paths")
            watches = []
        if not owns:
            _diag(diags, rel, ident, "owns", "A unit must own at least one source file in v1")

        def check_path_list(values: list[object], field_name: str, *, under: str) -> list[str]:
            clean: list[str] = []
            seen_local: set[str] = set()
            for value in values:
                reason = _path_format_reason(value, suffix=".py", prefix=under)
                if reason:
                    _diag(diags, rel, ident, value, f"Fix the {field_name} path: {reason}")
                    continue
                assert isinstance(value, str)
                if value in seen_local:
                    _diag(diags, rel, ident, value, f"Remove the duplicate {field_name} path")
                    continue
                seen_local.add(value)
                clean.append(value)
            return clean

        clean_owns = check_path_list(owns, "owns", under=SOURCE_PREFIX)
        clean_watches = check_path_list(watches, "watches", under=SOURCE_PREFIX)
        for path in clean_owns:
            owned_by_path.setdefault(path, []).append(uid_str)
            if inventory.tracked.get(path) == SYMLINK_MODE:
                _diag(diags, rel, ident, path, "Owned path is a symlink; own the regular tracked file instead")
            elif path not in source_set:
                _diag(diags, rel, ident, path, "Owned path is not a tracked source Python file (exact, case-sensitive match required)")
            elif _is_missing_on_disk(inventory, path):
                _diag(diags, rel, ident, path, "Owned path is tracked but deleted in the working tree; restore it or stage its deletion (git rm)")
        for path in clean_watches:
            if inventory.tracked.get(path) == SYMLINK_MODE:
                _diag(diags, rel, ident, path, "Watched path is a symlink; watch the regular tracked file instead")
            elif path not in source_set:
                _diag(diags, rel, ident, path, "Watched path is not a tracked source Python file (exact, case-sensitive match required)")
            elif _is_missing_on_disk(inventory, path):
                _diag(diags, rel, ident, path, "Watched path is tracked but deleted in the working tree; restore it or stage its deletion (git rm)")
        for path in sorted(set(clean_owns) & set(clean_watches)):
            _diag(diags, rel, ident, path, "A path cannot be both owned and watched by the same unit; keep it in owns only")

        entry_points = obj.get("entry_points") if isinstance(obj.get("entry_points"), list) else []
        allowed_bases = set(clean_owns) | set(clean_watches)
        seen_entry: set[str] = set()
        for entry in entry_points:
            if not isinstance(entry, str) or not entry:
                _diag(diags, rel, ident, entry, "Entry point must be a path with an optional #symbol suffix")
                continue
            if entry in seen_entry:
                _diag(diags, rel, ident, entry, "Remove the duplicate entry point")
                continue
            seen_entry.add(entry)
            base, sep, symbol = entry.partition("#")
            reason = _path_format_reason(base, suffix=".py", prefix=SOURCE_PREFIX)
            if reason:
                _diag(diags, rel, ident, entry, f"Fix the entry-point path: {reason}")
                continue
            if base not in allowed_bases:
                _diag(diags, rel, ident, entry, "Entry point must name an owned or watched path")
            if sep:
                if not SYMBOL_RE.match(symbol):
                    _diag(diags, rel, ident, entry, "Symbol must match #function or #Class.method")
                    continue
                if _is_missing_on_disk(inventory, base):
                    _diag(diags, rel, ident, entry, "Entry-point file is tracked but deleted in the working tree; restore it or stage its deletion (git rm)")
                    continue
                if base not in symbol_cache:
                    try:
                        symbol_cache[base] = _collect_symbols(read_tracked_text(inventory, base))
                    except (GitEvidenceError, SyntaxError, ValueError):
                        symbol_cache[base] = None
                symbols = symbol_cache[base]
                if symbols is None:
                    _diag(diags, rel, ident, entry, "Cannot parse the entry-point file with ast to resolve the symbol")
                elif symbol not in symbols:
                    _diag(diags, rel, ident, entry, "Symbol not found by ast in the entry-point file; fix the suffix or the code")

        tests_raw = obj.get("tests") if isinstance(obj.get("tests"), list) else []
        clean_tests = check_path_list(tests_raw, "tests", under="tests/")
        for path in clean_tests:
            if path not in inventory.tracked:
                _diag(diags, rel, ident, path, "Test path is not tracked in this snapshot; point tests at a tracked test file")
            elif inventory.tracked.get(path) == SYMLINK_MODE:
                _diag(diags, rel, ident, path, "Test path is a symlink; list the regular tracked test file instead")
            elif _is_missing_on_disk(inventory, path):
                _diag(diags, rel, ident, path, "Test path is tracked but deleted in the working tree; restore it or stage its deletion (git rm)")
        tests_reason = obj.get("tests_reason")
        if not clean_tests and tests_raw == []:
            if not _is_nonempty_str(tests_reason):
                _diag(diags, rel, ident, "tests", "An empty tests list requires a nonempty tests_reason")
            audits_for_reason = _string_list(obj.get("audits"))
            if "A11" in audit_codes and "A11" not in audits_for_reason:
                _diag(diags, rel, ident, "A11", "An empty tests list requires A11 in audits so the test gap stays an active audit")
        elif _is_nonempty_str(tests_reason):
            _diag(diags, rel, ident, "tests_reason", "Remove tests_reason when tests are listed; it is only for an empty tests list")

        invariants = obj.get("invariants")
        if not isinstance(invariants, list) or not invariants:
            _diag(diags, rel, ident, "invariants", "Define a nonempty invariants list")
        else:
            seen_inv: set[str] = set()
            for item in invariants:
                if not isinstance(item, dict):
                    _diag(diags, rel, ident, item, "Each invariant must be an object with id and text")
                    continue
                _check_fields(diags, rel, ident, item, frozenset({"id", "text"}), frozenset({"id", "text"}))
                iid = item.get("id")
                if not isinstance(iid, str) or not INVARIANT_ID_RE.match(iid):
                    _diag(diags, rel, ident, iid, "Invariant ID must match Ix (for example I1)")
                elif iid in seen_inv:
                    _diag(diags, rel, ident, iid, "Remove the duplicate invariant ID")
                else:
                    seen_inv.add(iid)
                if not _is_nonempty_str(item.get("text")):
                    _diag(diags, rel, ident, iid, "Every invariant needs nonempty text")

        audits = obj.get("audits") if isinstance(obj.get("audits"), list) else []
        audit_set: set[str] = set()
        for code in audits:
            if not isinstance(code, str) or not AUDIT_CODE_RE.match(code):
                _diag(diags, rel, ident, code, "Audits must be audit codes such as A01 or X01")
                continue
            if code in audit_set:
                _diag(diags, rel, ident, code, "Remove the duplicate audit code")
            audit_set.add(code)
            if audit_codes and code not in audit_codes:
                _diag(diags, rel, ident, code, "Audit code is not defined in taxonomy.json")
        exclusions_raw = obj.get("exclusions") if isinstance(obj.get("exclusions"), list) else []
        exclusion_set: set[str] = set()
        for item in exclusions_raw:
            if not isinstance(item, dict):
                _diag(diags, rel, ident, item, "Each exclusion must be an object with audit and reason")
                continue
            _check_fields(diags, rel, ident, item, frozenset({"audit", "reason"}), frozenset({"audit", "reason"}))
            code = item.get("audit")
            if not isinstance(code, str) or not AUDIT_CODE_RE.match(code):
                _diag(diags, rel, ident, code, "Exclusion audit must be an audit code such as A04 or X01")
                continue
            if audit_codes and code not in audit_codes:
                _diag(diags, rel, ident, code, "Exclusion audit code is not defined in taxonomy.json")
            if code in exclusion_set:
                _diag(diags, rel, ident, code, "Remove the duplicate exclusion")
            exclusion_set.add(code)
            if not _is_nonempty_str(item.get("reason")):
                _diag(diags, rel, ident, code, "Every exclusion needs a nonempty reason (no silent N/A)")
        for code in sorted(audit_set & exclusion_set):
            _diag(diags, rel, ident, code, "An audit cannot be both assigned and excluded; keep it in exactly one")
        if audit_codes:
            for code in sorted(audit_codes - audit_set - exclusion_set):
                _diag(diags, rel, ident, code, "Assign the audit or record an exclusion with a reason in exclusions")

        related = obj.get("related") if isinstance(obj.get("related"), list) else []
        seen_related: set[str] = set()
        for other in related:
            if not isinstance(other, str) or not UNIT_ID_RE.match(other):
                _diag(diags, rel, ident, other, "Related units must be unit IDs such as S1.3.5")
                continue
            if other in seen_related:
                _diag(diags, rel, ident, other, "Remove the duplicate related unit")
            seen_related.add(other)
            if other == uid_str:
                _diag(diags, rel, ident, other, "A unit must not list itself as related")

    for path, owners in sorted(owned_by_path.items()):
        if len(set(owners)) > 1:
            for owner in sorted(set(owners))[1:]:
                _diag(
                    diags, f"{UNITS_PREFIX}{owner}.json", owner, path,
                    "Each source path has exactly one accountable owner unit; remove it from this unit's owns",
                )

    # Related-unit and taxonomy/history cross-references need the full live ID set.
    live_ids_final = set(live_ids)
    for rel, obj in data.unit_files:
        if not isinstance(obj, dict):
            continue
        uid = obj.get("id") if isinstance(obj.get("id"), str) else "-"
        for other in _string_list(obj.get("related")):
            if UNIT_ID_RE.match(other) and other not in live_ids_final:
                _diag(diags, rel, uid, other, "Related unit does not exist; create it or remove the reference")
    if isinstance(data.taxonomy, dict):
        for item in data.taxonomy.get("end_to_end_paths") or []:
            if isinstance(item, dict):
                for unit_id in _string_list(item.get("units")):
                    if UNIT_ID_RE.match(unit_id) and unit_id not in live_ids_final:
                        _diag(diags, TAXONOMY_PATH, str(item.get("id")), unit_id, "Participating unit does not exist; create it or remove the reference")

    _validate_history(data, diags, live_ids_final)

    owned_set = set(owned_by_path)
    baseline_set = set(baseline_paths)
    for path in sorted(owned_set & baseline_set):
        owners = ",".join(sorted(set(owned_by_path[path])))
        _diag(diags, BASELINE_PATH, owners, path, "Path is both owned and in the baseline; remove it from the baseline (see baseline-proposal)")
    for path in sorted(source_set - owned_set - baseline_set):
        _diag(diags, BASELINE_PATH, "-", path, "Assign this source path to a unit or add it to the baseline after reviewing baseline-proposal output")

    unique = sorted({(d.file, d.id, d.value, d.action) for d in diags})
    return [Diagnostic(file=f, id=i, value=v, action=a) for f, i, v, a in unique]


def _module_for_path(path: str) -> str:
    rel = path[len("src/"):-len(".py")]
    parts = rel.split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def static_importers(
    inventory: Inventory, owned_paths: list[str], *, include_owned: bool = False
) -> dict[str, list[str]]:
    """Static ``ast`` import scan: which tracked source files import a target module.

    This is a list of callers to inspect, not a reachability proof: dynamic
    dispatch and string-based registration are invisible to it.

    Importers among ``owned_paths`` are left out, which is right for one unit's files. A scan over
    several units must pass ``include_owned=True`` and drop each unit's own files itself, or every
    caller that belongs to another unit goes missing.
    """
    targets = {path: _module_for_path(path) for path in owned_paths if path.startswith("src/") and path.endswith(".py")}
    importers: dict[str, list[str]] = {path: [] for path in targets}
    by_module: dict[str, list[str]] = {}
    for path, target_module in targets.items():
        by_module.setdefault(target_module, []).append(path)
    scanned = [path for path in inventory.source_python() if include_owned or path not in targets]
    prefetch_tracked(inventory, scanned)
    for path in scanned:
        try:
            tree = ast.parse(read_tracked_text(inventory, path))
        except (GitEvidenceError, SyntaxError, ValueError):
            continue
        module = _module_for_path(path)
        package_parts = module.split(".") if path.endswith("/__init__.py") else module.split(".")[:-1]
        imported: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    keep = package_parts[: len(package_parts) - (node.level - 1)] if node.level - 1 <= len(package_parts) else []
                    base_parts = keep + (node.module.split(".") if node.module else [])
                else:
                    base_parts = node.module.split(".") if node.module else []
                base = ".".join(base_parts)
                if base:
                    imported.append(base)
                for alias in node.names:
                    imported.append(f"{base}.{alias.name}" if base else alias.name)
        # Importing a.b.c also imports a and a.b.
        prefixes: set[str] = set()
        for name in imported:
            parts = name.split(".")
            prefixes.update(".".join(parts[:end]) for end in range(1, len(parts) + 1))
        for prefix in prefixes & by_module.keys():
            for owned_path in by_module[prefix]:
                if owned_path != path:
                    importers[owned_path].append(path)
    return {path: sorted(paths) for path, paths in sorted(importers.items())}


def _taxonomy_codes(data: RegistryData) -> set[str]:
    codes: set[str] = set()
    if isinstance(data.taxonomy, dict):
        for item in data.taxonomy.get("audits") or []:
            if isinstance(item, dict) and isinstance(item.get("code"), str):
                codes.add(item["code"])
    return codes


def build_scope(inventory: Inventory, unit_id: str, data: RegistryData | None = None) -> dict[str, object]:
    registry = data if data is not None else load_registry(inventory)
    unit = registry.units_by_id[unit_id]
    owns = sorted(_string_list(unit.get("owns")))
    importers = static_importers(inventory, owns)
    audits = _string_list(unit.get("audits"))
    exclusion_codes = {
        item["audit"] for item in (unit.get("exclusions") or [])
        if isinstance(item, dict) and isinstance(item.get("audit"), str)
    }
    invariants = [
        item for item in (unit.get("invariants") or []) if isinstance(item, dict)
    ]
    return {
        "audits": sorted(audits),
        "callers_to_inspect": sorted({p for paths in importers.values() for p in paths}),
        "entry_points": _string_list(unit.get("entry_points")),
        "exclusions": unit.get("exclusions") if isinstance(unit.get("exclusions"), list) else [],
        "id": unit_id,
        "invariants": sorted(invariants, key=lambda item: str(item.get("id"))),
        "owns": owns,
        "parent": unit.get("parent") if isinstance(unit.get("parent"), str) else unit_id.rsplit(".", 1)[0],
        "related": sorted(_string_list(unit.get("related"))),
        "responsibility": unit.get("responsibility"),
        "risk": unit.get("risk"),
        "static_importers": importers,
        "tests": sorted(_string_list(unit.get("tests"))),
        "title": unit.get("title"),
        "unassessed_audits": sorted(_taxonomy_codes(registry) - set(audits) - exclusion_codes),
        "watches": sorted(_string_list(unit.get("watches"))),
    }


def owned_paths(data: RegistryData) -> set[str]:
    owned: set[str] = set()
    for obj in data.units_by_id.values():
        owned.update(_string_list(obj.get("owns")))
    return owned


def baseline_proposal(inventory: Inventory, data: RegistryData | None = None) -> dict[str, object]:
    """Proposed baseline changes as data. This never writes any file."""
    registry = data if data is not None else load_registry(inventory)
    owned = owned_paths(registry)
    reasons = {path: reason for path, reason in _baseline_entries(registry, None)}
    source_set = set(inventory.source_python())
    proposed_paths = sorted(source_set - owned)
    entries = [
        {"path": path, "reason": reasons.get(path) or DEFAULT_BASELINE_REASON}
        for path in proposed_paths
    ]
    baseline_obj = registry.baseline if isinstance(registry.baseline, dict) else {}
    return {
        "add": sorted(path for path in proposed_paths if path not in reasons),
        "base_ref": baseline_obj.get("base_ref"),
        "counts": {
            "baseline": len(reasons),
            "owned": len(owned),
            "proposed": len(entries),
            "source_python": len(source_set),
        },
        "entries": entries,
        "owned": sorted(owned),
        "ref": inventory.ref,
        "remove_now_owned": sorted(path for path in reasons if path in owned),
        "remove_stale": sorted(path for path in reasons if path not in source_set),
    }
