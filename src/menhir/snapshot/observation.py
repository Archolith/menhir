"""Versioned, metadata-only project observations. No graph identity or write authority.

Rows have fixed columns. Directory and file paths encode containment, the first
column of a symbol or endpoint encodes declaration or exposure. Call references
use the scanner's qualified symbol paths. The digest covers every field except
itself and establishes integrity only.
"""

from __future__ import annotations

import hashlib
import json
import platform
import re
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from menhir.domain.utils import symbol_structure_path
from menhir.infrastructure.polyglot_treesitter_core import lang_for_path
from menhir.infrastructure.project_scanner_core import SCANNER_SCHEMA_VERSION, ProjectScanResult
from menhir.snapshot.policy import excluded_dir_reason, is_local_receipt, secret_risk_label
from menhir.snapshot.protocol import BUNDLE_POLICY_VERSION, collision_key, normalize_bundle_path

OBSERVATION_VERSION = 1
MAX_OBSERVATION_BYTES = 32 * 1024 * 1024
MAX_OBSERVATION_CHUNKS = 4096
_PARSERS = ("tree-sitter", "tree-sitter-language-pack")
_COUNTS = {
    "discovered",
    "eligible",
    "indexed",
    "omitted_files",
    "nested_repos",
    "truncated",
    "unread_imports",
    "omitted_records",
}
_TABLES = {"directories", "files", "symbols", "endpoints", "dependencies", "imports", "tests", "calls"}
_FIELDS = _TABLES | {"schema", "scanner", "policy", "parsers", "commit", "dirty", "coverage"}
_DEPENDENCY = re.compile(r"(?:@[a-zA-Z0-9_-][a-zA-Z0-9_.-]*/)?[a-zA-Z0-9_][a-zA-Z0-9_.+-]{0,213}")
_ROUTE = re.compile(r"(?:(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS) )?/(?:[\w.{}:-]+/)*[\w.{}:-]*")


class ObservationError(ValueError):
    """Safe for reporting. Do not include input values or scanner paths."""


def _require(condition: bool) -> None:
    if not condition:
        raise ObservationError("observation.invalid")


def _identifier(value: str) -> bool:
    return len(value) <= 255 and value.replace("$", "_").isidentifier()


def _endpoint(kind: str, name: str) -> bool:
    if kind == "http_route":
        return len(name) <= 512 and _ROUTE.fullmatch(name) is not None
    return kind in ("mcp_tool", "cli_command") and _identifier(name.replace("-", "_"))


def _canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _parser_versions(paths: set[str]) -> dict[str, str]:
    versions = {"python": platform.python_version()}
    if any(lang_for_path(path) for path in paths):
        try:
            versions.update({name: version(name) for name in _PARSERS})
        except PackageNotFoundError:
            raise ObservationError("observation.parser_unavailable") from None
    return versions


def _project(scan: ProjectScanResult) -> dict[str, Any]:
    """Project only explicitly allowed identifiers. Discard unresolved references."""
    files = sorted([f.rel_path, f.role, f.symbols_truncated] for f in scan.files)
    paths = {f.rel_path for f in scan.files}
    # Collapse overloads to the first declaration in source order. The scanner
    # identifies calls by qualified name, with no overload discriminator.
    symbols: dict[str, list[Any]] = {}
    omitted = len(scan.cross_project_refs)
    for s in sorted(scan.symbols, key=lambda s: (s.line_no, s.kind)):
        if s.file_path not in paths or not _identifier(s.name) or (s.parent and not _identifier(s.parent)):
            omitted += 1
            continue
        key = symbol_structure_path(s.file_path, s.name, s.parent)
        if key in symbols:
            omitted += 1
            continue
        symbols[key] = [s.file_path, s.name, s.parent, s.kind, s.line_no]

    def links(pairs: set[tuple[str, str]], allowed: set[str]) -> list[list[str]]:
        nonlocal omitted
        kept = [[a, b] for a, b in sorted(pairs) if a in allowed and b in allowed]
        omitted += len(pairs) - len(kept)
        return kept

    dependencies = {d for d in scan.dependencies if _DEPENDENCY.fullmatch(d) and len(d) <= 214}
    endpoints = {
        (e.file_path, e.kind, e.name)
        for e in scan.endpoints
        if e.file_path in paths and _endpoint(e.kind, e.name)
    }
    omitted += len(set(scan.dependencies)) - len(dependencies)
    omitted += len(scan.endpoints) - len(endpoints)
    return {
        "schema": OBSERVATION_VERSION,
        "scanner": SCANNER_SCHEMA_VERSION,
        "policy": BUNDLE_POLICY_VERSION,
        "parsers": _parser_versions(paths),
        "commit": scan.indexed_commit,
        "dirty": scan.indexed_dirty,
        "directories": sorted(d.rel_path for d in scan.directories),
        "files": files,
        "dependencies": sorted(dependencies),
        "symbols": sorted(symbols.values()),
        "endpoints": [list(row) for row in sorted(endpoints)],
        "imports": links({(i.source_path, i.target_path) for i in scan.imports}, paths),
        "tests": links({(t.test_path, t.source_path) for t in scan.test_edges}, paths),
        "calls": links({(c.caller_path, c.callee_path) for c in scan.call_edges}, set(symbols)),
        "coverage": {
            "discovered": scan.files_discovered,
            "eligible": scan.files_eligible,
            "indexed": scan.files_indexed,
            "omitted_files": scan.omitted_files,
            "nested_repos": len(scan.nested_repos),
            "truncated": len(scan.truncated_symbol_files),
            "unread_imports": len(scan.import_sources_unread),
            "omitted_records": omitted,
        },
    }


def _validate_paths(data: dict[str, Any]) -> set[str]:
    seen: set[str] = set()
    directories: set[str] = set()
    files: set[str] = set()

    def check(path: str) -> None:
        normalize_bundle_path(path)
        key = collision_key(path)
        _require(key not in seen and ":" not in path)
        _require(not (secret_risk_label(path) or excluded_dir_reason(path) or is_local_receipt(path)))
        _require("/" not in path or path.rpartition("/")[0] in directories)
        seen.add(key)

    for directory in data["directories"]:
        _require(isinstance(directory, str))
        check(directory)
        _require(not excluded_dir_reason(directory + "/file"))
        directories.add(directory)
    for path, role, truncated in data["files"]:
        _require(isinstance(path, str) and type(truncated) is bool)
        check(path)
        _require(role in ("config", "entrypoint", "test", "file", "endpoint"))
        files.add(path)
    return files


def _validate(data: dict[str, Any]) -> None:
    _require(data.keys() == _FIELDS)
    for key, expected in (
        ("schema", OBSERVATION_VERSION),
        ("scanner", SCANNER_SCHEMA_VERSION),
        ("policy", BUNDLE_POLICY_VERSION),
    ):
        _require(type(data[key]) is int and data[key] == expected)
    _require(type(data["dirty"]) is bool)
    _require(re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})?", data["commit"]) is not None)
    for key in _TABLES:
        rows = data[key]
        _require(isinstance(rows, list))
        if key not in ("directories", "dependencies"):
            _require(all(isinstance(row, list) for row in rows))
        _require(all(a < b for a, b in zip(rows, rows[1:])))

    files = _validate_paths(data)
    parsers = data["parsers"]
    expected_parsers = {"python"}
    if any(lang_for_path(path) for path in files):
        expected_parsers.update(_PARSERS)
    _require(isinstance(parsers, dict) and parsers.keys() == expected_parsers)
    _require(all(re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", v) for v in parsers.values()))
    counts = data["coverage"]
    _require(isinstance(counts, dict) and counts.keys() == _COUNTS)
    _require(all(type(v) is int and 0 <= v < 2**31 for v in counts.values()))
    _require(counts["discovered"] >= counts["eligible"] >= counts["indexed"] == len(files))
    _require(counts["truncated"] == sum(row[2] for row in data["files"]))
    _require(counts["unread_imports"] <= len(files))
    for dep in data["dependencies"]:
        _require(len(dep) <= 214 and _DEPENDENCY.fullmatch(dep) is not None)
    for path, kind, name in data["endpoints"]:
        _require(path in files and _endpoint(kind, name))
    symbols: set[str] = set()
    for path, name, parent, kind, line in data["symbols"]:
        _require(path in files and _identifier(name) and (parent == "" or _identifier(parent)))
        _require(kind in ("class", "function", "method") and type(line) is int and 0 < line < 2**31)
        ref = symbol_structure_path(path, name, parent)
        _require(ref not in symbols)
        symbols.add(ref)
    for key in ("imports", "tests", "calls"):
        allowed = symbols if key == "calls" else files
        for a, b in data[key]:
            _require(a in allowed and b in allowed)


def encode_observation(scan: ProjectScanResult) -> bytes:
    """Encode a locally selected scan with no source text or server-owned fields."""
    data = _project(scan)
    try:
        _validate(data)
        data["digest"] = hashlib.sha256(_canonical(data)).hexdigest()
        payload = _canonical(data)
        _require(len(payload) <= MAX_OBSERVATION_BYTES)
        return payload
    except (TypeError, ValueError):
        raise ObservationError("observation.invalid") from None


def decode_observation(payload: bytes) -> dict[str, Any]:
    """Reject noncanonical bytes (including duplicate JSON keys), malformed data and stale digests."""
    _require(isinstance(payload, bytes) and len(payload) <= MAX_OBSERVATION_BYTES)
    try:
        data = json.loads(payload.decode("utf-8"))
        _require(isinstance(data, dict) and _canonical(data) == payload)
        digest = data.pop("digest")
        _require(digest == hashlib.sha256(_canonical(data)).hexdigest())
        _validate(data)
        data["digest"] = digest
        return data
    except (AttributeError, KeyError, RecursionError, TypeError, ValueError):
        raise ObservationError("observation.invalid") from None
