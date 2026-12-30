"""Versioned, lossless project observations. No graph identity or write authority.

An observation carries every field of a local ``ProjectScanResult`` except the host-local
``name`` and ``root_path`` and the server-assigned identity and generation fields, so a
server can rebuild the exact scan with ``observation_to_scan``. Rows have fixed columns and
are sorted. No file contents or source bodies are sent: only paths, names, signatures,
first docstring lines and edges, as the scanner emits them. Credentials the text patterns in
``snapshot.policy`` recognise are replaced in that free text before encoding (#814), and an
observation that still holds one is refused on decode. Validation checks safety bounds
and refuses the whole observation on any violation; it never drops or rewrites a row.
The digest covers every field except itself and establishes integrity only.
"""

from __future__ import annotations

import hashlib
import json
import math
import platform
import re
import unicodedata
from importlib.metadata import PackageNotFoundError, version
from typing import Any

from menhir.infrastructure.polyglot_treesitter_core import EXT_TO_LANG, lang_for_path
from menhir.infrastructure.project_scanner_core import (
    _STACK_SIGNALS,
    SCANNER_SCHEMA_VERSION,
    CallEdge,
    CrossProjectRef,
    DirEntry,
    EndpointEntry,
    FileEntry,
    ImportEdge,
    NameUse,
    NestedRepo,
    ProjectScanResult,
    SymbolEntry,
    TestEdge,
)
from menhir.infrastructure.project_scanner_dependencies import (
    _FAMILY_FALLBACK_RUNNERS,
    _JS_TEST_RUNNERS,
    _SIGNAL_TEST_RUNNERS,
    GRADLE_RUNNER_PATTERN,
)
from menhir.snapshot.policy import (
    excluded_dir_reason,
    is_local_receipt,
    redact_secret_text,
    secret_risk_label,
    secret_text_found,
)
from menhir.snapshot.protocol import BUNDLE_POLICY_VERSION, collision_key, normalize_bundle_path

OBSERVATION_VERSION = 1
MAX_OBSERVATION_BYTES = 32 * 1024 * 1024
MAX_OBSERVATION_CHUNKS = 4096
MAX_INT = 2**31
# Per-field string length caps, in characters, comfortably above what the scanner emits.
CAP_LABEL = 128  # roles, kinds, runners, mechanisms, decorators, stack, stack roots
CAP_NAME = 512  # symbol, parent, endpoint and project names, dependencies
CAP_PATH = 1024  # relative paths
CAP_SYMBOL_PATH = 2 * CAP_PATH + 2 * CAP_NAME + 8  # file::Parent.name call references
#: Tab is the one control character allowed: scanner first-line texts may contain it.
CAP_TEXT = 4096  # docstring first lines, descriptions, purposes, evidence
CAP_SIGNATURE = 16384  # Python signatures come from ast.unparse and are not truncated by the scanner
CAP_URL = 2048  # normalised repository locator
CAP_HASH = 256  # scan fingerprint
_PARSERS = ("tree-sitter", "tree-sitter-language-pack")
# Release, pre-release, post-release and local version suffixes (for example 3.13.0rc1, 0.8.1.post1).
_VERSION = r"[0-9]+(?:\.[0-9]+){1,3}[0-9A-Za-z.+-]{0,32}"
_COVERAGE = {"discovered", "eligible", "indexed", "omitted_files", "unfollowed_imports"}
_FLAT = {"dependencies": CAP_NAME, "truncated": CAP_PATH, "unread": CAP_PATH}
# Column kinds: a string cap, "b" bool, "i" bounded non-negative int, "f" finite float.
_ROWS: dict[str, tuple[Any, ...]] = {
    "directories": (CAP_PATH, CAP_TEXT),
    "files": (CAP_PATH, CAP_LABEL, CAP_TEXT, "b", "f", CAP_PATH, CAP_LABEL),
    "symbols": (CAP_PATH, CAP_NAME, CAP_NAME, CAP_LABEL, "i", CAP_SIGNATURE, CAP_TEXT, CAP_LABEL),
    "endpoints": (CAP_PATH, CAP_LABEL, CAP_NAME),
    "imports": (CAP_PATH, CAP_PATH),
    "tests": (CAP_PATH, CAP_PATH),
    "calls": (CAP_SYMBOL_PATH, CAP_SYMBOL_PATH),
    "names": (CAP_NAME, "i", "i"),
    "references": (CAP_NAME, CAP_LABEL, CAP_TEXT),
    "nested": (CAP_PATH, CAP_NAME),
}
_TABLES = set(_FLAT) | set(_ROWS)
_SCALARS = {
    "schema",
    "scanner",
    "policy",
    "parsers",
    "commit",
    "dirty",
    "repository",
    "stack",
    "description",
    "fingerprint",
    "coverage",
}
_FIELDS = _TABLES | _SCALARS


# Closed label sets: exactly what the scanner can emit. A label outside its set refuses the
# observation, because some are acted on downstream (test_runner becomes a shell command in
# structure_queries._command_for). Sources: project_scanner_classification._classify_file_role
# (roles), project_scanner_symbols and polyglot_treesitter_symbols (kinds), _detect_decorator,
# project_scanner_edges (endpoint kinds, reference mechanisms; `shared_db` and `cli_command`
# are documented on the dataclasses but never emitted), _STACK_SIGNALS plus _detect_stack.
_ROLES = frozenset({"file", "entrypoint", "config", "test", "document"})
_SYMBOL_KINDS = frozenset({"class", "function", "method", "theorem", "lemma"})
_DECORATORS = frozenset({"", "property", "classmethod", "staticmethod"})
_ENDPOINT_KINDS = frozenset({"mcp_tool", "http_route"})
_MECHANISMS = frozenset({"http", "import"})
_STACKS = frozenset({stack for _, stack in _STACK_SIGNALS} | {"unknown", "lean"})
_RUNNERS = frozenset(
    {"", "gradle test", *_SIGNAL_TEST_RUNNERS.values(), *_FAMILY_FALLBACK_RUNNERS.values(), *_JS_TEST_RUNNERS}
)
# Closed-set columns by table: column index -> allowed values.
_LABELS: dict[str, dict[int, frozenset[str]]] = {
    "files": {1: _ROLES},
    "symbols": {3: _SYMBOL_KINDS, 7: _DECORATORS},
    "endpoints": {1: _ENDPOINT_KINDS},
    "references": {1: _MECHANISMS},
}


def _runner_ok(value: str) -> bool:
    return value in _RUNNERS or GRADLE_RUNNER_PATTERN.fullmatch(value) is not None


def _stack_root_ok(value: str) -> bool:
    if value in ("", "."):
        return True
    parts = value.split("/")
    return not value.startswith("/") and all(p not in ("", ".", "..") for p in parts) and "\\" not in value


class ObservationError(ValueError):
    """Safe for reporting. Do not include input values or scanner paths."""


class ObservationTooLarge(ObservationError):
    """A valid observation over ``MAX_OBSERVATION_BYTES``; ``fit`` is the share that would fit."""

    def __init__(self, size: int) -> None:
        super().__init__(f"observation.too_large: {size} bytes, limit {MAX_OBSERVATION_BYTES}")
        self.fit = MAX_OBSERVATION_BYTES / size


def _require(condition: bool) -> None:
    if not condition:
        raise ObservationError("observation.invalid")


def _text_ok(value: object, cap: int) -> bool:
    return (
        type(value) is str
        and len(value) <= cap
        and not any(ch != "\t" and unicodedata.category(ch) == "Cc" for ch in value)
    )


def _cell_ok(value: object, kind: str) -> bool:
    if kind == "b":
        return type(value) is bool
    if kind == "i":
        return type(value) is int and 0 <= value < MAX_INT
    if kind == "f":
        return type(value) is float and math.isfinite(value)
    return _text_ok(value, kind)


def _canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def observation_contract() -> dict[str, int | str]:
    """What this build accepts, for negotiation before any bytes are sent.

    ``languages`` digests the extension to language map that decides which parsers an
    observation must declare, so a scanner and a server that disagree on it are refused at begin.
    """
    languages = "\n".join(f"{ext}={lang}" for ext, lang in sorted(EXT_TO_LANG.items()))
    return {
        "schema": OBSERVATION_VERSION,
        "scanner": SCANNER_SCHEMA_VERSION,
        "policy": BUNDLE_POLICY_VERSION,
        "languages": hashlib.sha256(languages.encode()).hexdigest(),
    }


def _parser_versions(paths: set[str]) -> dict[str, str]:
    versions = {"python": platform.python_version()}
    if any(lang_for_path(path) for path in paths):
        try:
            versions.update({name: version(name) for name in _PARSERS})
        except PackageNotFoundError:
            raise ObservationError("observation.parser_unavailable") from None
    return versions


def _project(scan: ProjectScanResult) -> dict[str, Any]:
    """Project every scan field except host-local and server-assigned ones. Rows are sorted.

    Free text is redacted before sorting (#814), so the order checked on decode is the order of
    what is actually sent.
    """
    paths = {f.rel_path for f in scan.files}
    r = redact_secret_text
    return {
        "schema": OBSERVATION_VERSION,
        "scanner": SCANNER_SCHEMA_VERSION,
        "policy": BUNDLE_POLICY_VERSION,
        "parsers": _parser_versions(paths),
        "commit": scan.indexed_commit,
        "dirty": scan.indexed_dirty,
        "repository": scan.indexed_repository,
        "stack": scan.stack,
        "description": r(scan.description),
        "fingerprint": scan.scan_fingerprint,
        "directories": sorted([d.rel_path, r(d.purpose)] for d in scan.directories),
        "files": sorted(
            [
                f.rel_path,
                f.role,
                r(f.description),
                f.symbols_truncated,
                float(f.file_mtime),
                f.stack_root,
                f.test_runner,
            ]
            for f in scan.files
        ),
        "symbols": sorted(
            [
                s.file_path, s.name, s.parent, s.kind, s.line_no,
                r(s.signature), r(s.docstring), r(s.decorator),
                *([s.proof_hash] if s.proof_hash else []),
            ]
            for s in scan.symbols
        ),
        "endpoints": sorted([e.file_path, e.kind, r(e.name)] for e in scan.endpoints),
        "dependencies": sorted(r(d) for d in scan.dependencies),
        "imports": sorted([i.source_path, i.target_path] for i in scan.imports),
        "tests": sorted([t.test_path, t.source_path] for t in scan.test_edges),
        "calls": sorted([c.caller_path, c.callee_path] for c in scan.call_edges),
        "names": sorted([n.name, n.uses, n.unmatched] for n in scan.name_uses or []),
        "references": sorted(
            [ref.target_project, ref.mechanism, r(ref.evidence)] for ref in scan.cross_project_refs
        ),
        "truncated": sorted(scan.truncated_symbol_files),
        "unread": sorted(scan.import_sources_unread),
        "nested": sorted([n.rel_path, n.name] for n in scan.nested_repos),
        "coverage": {
            "discovered": scan.files_discovered,
            "eligible": scan.files_eligible,
            "indexed": scan.files_indexed,
            "omitted_files": scan.omitted_files,
            "unfollowed_imports": scan.files_unfollowed_imports,
        },
    }


def _validate_paths(data: dict[str, Any]) -> set[str]:
    seen: set[str] = set()
    directories: set[str] = set()
    files: set[str] = set()

    def check(path: str, *, directory: bool = False) -> None:
        normalize_bundle_path(path)
        key = collision_key(path)
        _require(key not in seen and ":" not in path)
        # File-name secret rules do not apply to directory names (a venv named .env is not a key),
        # but the secret-directory rule does: a directory is checked as `<dir>/.`, as the scanner
        # asks, so an observation listing `.ssh` or anything inside it is refused.
        secret_path = path + "/." if directory else path
        _require(not (secret_risk_label(secret_path) or excluded_dir_reason(path) or is_local_receipt(path)))
        _require("/" not in path or path.rpartition("/")[0] in directories)
        seen.add(key)

    for directory, _purpose in data["directories"]:
        check(directory, directory=True)
        _require(not excluded_dir_reason(directory + "/file"))
        directories.add(directory)
    for row in data["files"]:
        check(row[0])
        files.add(row[0])
    return files


#: (table, column) of every free-text cell an observation carries.
_TEXT_CELLS = (
    ("directories", 1),
    ("files", 2),
    ("symbols", 5),
    ("symbols", 6),
    ("symbols", 7),
    ("endpoints", 2),
    ("references", 2),
)


def _refuse_secret_text(data: dict[str, Any]) -> None:
    """The server's check (#814): an encoder redacts these, so a hit means the sender did not."""
    texts = [data["description"], *data["dependencies"]]
    texts.extend(row[column] for table, column in _TEXT_CELLS for row in data[table])
    if any(secret_text_found(text) for text in texts):
        raise ObservationError("observation.secret")


def _validate(data: dict[str, Any]) -> None:
    _require(isinstance(data, dict) and data.keys() == _FIELDS)
    for key, expected in (
        ("schema", OBSERVATION_VERSION),
        ("scanner", SCANNER_SCHEMA_VERSION),
        ("policy", BUNDLE_POLICY_VERSION),
    ):
        _require(type(data[key]) is int and data[key] == expected)
    _require(type(data["dirty"]) is bool)
    _require(type(data["commit"]) is str and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})?", data["commit"]))
    for key, cap in (
        ("repository", CAP_URL),
        ("stack", CAP_LABEL),
        ("description", CAP_TEXT),
        ("fingerprint", CAP_HASH),
    ):
        _require(_text_ok(data[key], cap))
    for key, cap in _FLAT.items():
        rows = data[key]
        _require(isinstance(rows, list) and all(_text_ok(row, cap) for row in rows))
        _require(all(a <= b for a, b in zip(rows, rows[1:], strict=False)))
    for key, columns in _ROWS.items():
        rows = data[key]
        _require(isinstance(rows, list))
        for row in rows:
            if key == "symbols" and isinstance(row, list) and len(row) == 9:
                _require(row[3] in ("theorem", "lemma") and type(row[8]) is str)
                _require(re.fullmatch("[0-9a-f]{64}", row[8]) is not None)
                row = row[:8]
            _require(isinstance(row, list) and len(row) == len(columns))
            _require(all(_cell_ok(cell, kind) for cell, kind in zip(row, columns, strict=True)))
        _require(all(a <= b for a, b in zip(rows, rows[1:], strict=False)))
        for column, allowed in _LABELS.get(key, {}).items():
            _require(all(row[column] in allowed for row in rows))
    _require(data["stack"] in _STACKS)
    _refuse_secret_text(data)
    _require(all(_runner_ok(row[6]) and _stack_root_ok(row[5]) for row in data["files"]))

    files = _validate_paths(data)
    # Rows that declare something about a file must name a scanned file. The scanner caps
    # files before extracting symbols, endpoints and the truncated and unread lists.
    _require(all(row[0] in files for row in data["symbols"]))
    _require(all(row[0] in files for row in data["endpoints"]))
    _require(all(path in files for path in data["truncated"]))
    _require(all(path in files for path in data["unread"]))
    parsers = data["parsers"]
    expected_parsers = {"python"}
    if any(lang_for_path(path) for path in files):
        expected_parsers.update(_PARSERS)
    _require(isinstance(parsers, dict) and parsers.keys() == expected_parsers)
    _require(all(type(v) is str and re.fullmatch(_VERSION, v) for v in parsers.values()))
    counts = data["coverage"]
    _require(isinstance(counts, dict) and counts.keys() == _COVERAGE)
    _require(all(type(v) is int and 0 <= v < MAX_INT for v in counts.values()))
    _require(counts["discovered"] >= counts["eligible"] >= counts["indexed"] == len(files))
    _require(counts["unfollowed_imports"] <= len(files))


def encode_observation(scan: ProjectScanResult) -> bytes:
    """Encode a locally selected scan with no source text or server-owned fields."""
    data = _project(scan)
    try:
        _validate(data)
        data["digest"] = hashlib.sha256(_canonical(data)).hexdigest()
        payload = _canonical(data)
        if len(payload) > MAX_OBSERVATION_BYTES:
            raise ObservationTooLarge(len(payload))
        return payload
    except ObservationError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError):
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
    except ObservationError:
        raise
    except (AttributeError, KeyError, RecursionError, TypeError, ValueError):
        raise ObservationError("observation.invalid") from None


def observation_to_scan(data: dict[str, Any], *, name: str, root_path: str) -> ProjectScanResult:
    """Rebuild the scan a decoded observation describes. Row order is the encoder's sort order.

    ``name`` and ``root_path`` are the receiver's. Identity and generation fields keep their
    defaults for the receiver to assign.
    """
    try:
        body = {k: v for k, v in data.items() if k != "digest"}
        _validate(body)
        coverage = body["coverage"]
        return ProjectScanResult(
            name=name,
            root_path=root_path,
            stack=body["stack"],
            description=body["description"],
            directories=[DirEntry(path, purpose) for path, purpose in body["directories"]],
            files=[FileEntry(*row) for row in body["files"]],
            dependencies=list(body["dependencies"]),
            imports=[ImportEdge(*row) for row in body["imports"]],
            test_edges=[TestEdge(*row) for row in body["tests"]],
            endpoints=[EndpointEntry(name=n, file_path=p, kind=k) for p, k, n in body["endpoints"]],
            cross_project_refs=[CrossProjectRef(*row) for row in body["references"]],
            scan_fingerprint=body["fingerprint"],
            symbols=[
                SymbolEntry(
                    file_path=path,
                    name=sym,
                    kind=kind,
                    line_no=line,
                    signature=signature,
                    docstring=docstring,
                    parent=parent,
                    decorator=decorator,
                    proof_hash=extra[0] if extra else "",
                )
                for path, sym, parent, kind, line, signature, docstring, decorator, *extra in body["symbols"]
            ],
            truncated_symbol_files=list(body["truncated"]),
            call_edges=[CallEdge(*row) for row in body["calls"]],
            name_uses=[NameUse(*row) for row in body["names"]],
            import_sources_unread=list(body["unread"]),
            files_discovered=coverage["discovered"],
            files_eligible=coverage["eligible"],
            files_indexed=coverage["indexed"],
            nested_repos=[NestedRepo(*row) for row in body["nested"]],
            indexed_commit=body["commit"],
            indexed_repository=body["repository"],
            indexed_dirty=body["dirty"],
            omitted_files=coverage["omitted_files"],
            files_unfollowed_imports=coverage["unfollowed_imports"],
            function_folders=[],  # an upload holds what its size allows
            filled_folders=[],
            folders_without_functions=None if body["truncated"] else [],
        )
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ObservationError("observation.invalid") from None
