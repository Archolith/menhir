"""Evidence records, snapshots and staleness for section audits (P2).

A record in ``.agent/audit/records/<review-uuid>.json`` is the immutable
fact sheet of one review: which unit (or E path) and audit codes were
examined, at which full commit, with which evidence-file blob IDs, unit and
taxonomy digests, verdicts, findings and unknowns. Narrative lives in the
linked human review under ``.agent/reviews/``; a record never certifies a
review by itself, and ``snapshot`` only prints a template for a human to
complete. Records are never edited after filing: corrections, re-reviews
and finding resolutions are new records that supersede or reference the
earlier ones.

Coverage is derived, never stored: per unit and audit code a cell is
``current``, ``stale``, ``unknown``, ``never_reviewed`` or
``justified_na`` when recomputed against a target tree. A tool must never
promote a cell to current just because it discovered the files.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .inventory import (
    GitEvidenceError,
    Inventory,
    _git_bytes,
    build_inventory,
    is_shallow_repository,
    prefetch_tracked,
    read_tracked_text,
    try_resolve_ref,
)
from .registry import (
    AUDIT_CODE_RE,
    E_PATH_RE,
    UNIT_ID_RE,
    Diagnostic,
    RegistryData,
    _collect_symbols,
    _path_format_reason,
    _strict_loads,
    load_registry,
    static_importers,
)

METHOD_VERSION = 1
RECORDS_PREFIX = ".agent/audit/records/"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
FINDING_ID_RE = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/F\d{2}$")
UNWIRED_NAME_RE = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)?\Z")
VERDICTS = ("pass", "fail", "blocked", "not_run")
FINDING_STATUSES = ("open", "resolved")

RECORD_FIELDS = frozenset(
    {
        "schema", "review_uuid", "reviewer", "reviewed_at", "repository",
        "reviewed_commit", "unit", "end_to_end_path", "audits",
        "method_version", "prior_review_uuid", "supersedes_review_uuid",
        "scope_notes", "exclusions", "verdicts", "evidence", "findings",
        "unknowns", "linked_review_path", "unwired_code",
    }
)
RECORD_REQUIRED = RECORD_FIELDS - {"unit", "end_to_end_path", "unwired_code"}
EVIDENCE_FIELDS = frozenset(
    {
        "files", "unit_definition_digest", "taxonomy_digest",
        "observed_callers", "configurations", "contracts_checked", "test_results",
    }
)
UNWIRED_ITEM_FIELDS = frozenset({"symbol", "reachability", "evidence", "disposition", "reason"})
UNWIRED_WIRED = ("LIVE", "OPT_IN", "CONDITIONAL")
UNWIRED_DISPOSITIONS = ("wire_in", "remove", "keep", "undecided")


@dataclass
class EvidenceRecord:
    path: str
    data: dict[str, object] | None = None


@dataclass
class LoadedRecords:
    records: list[EvidenceRecord] = field(default_factory=list)
    load_diags: list[Diagnostic] = field(default_factory=list)


def canonical_digest(obj: object) -> str:
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def unit_definition_digest(unit: dict[str, object]) -> str:
    return canonical_digest(unit)


def taxonomy_digest(taxonomy: object) -> str:
    return canonical_digest(taxonomy)


def _is_uuid(value: object) -> bool:
    return isinstance(value, str) and bool(UUID_RE.match(value))


def _is_nonempty_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


_SECRET_PATTERNS = (
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    re.compile(r"(?i)\b(?:password|passwd|api[_-]?key|access[_-]?token|secret)\s*[:=]\s*\S+"),
    re.compile(r"\b(?:sk-[\w-]{8,}|ghp_[\w]{8,}|github_pat_[\w_]{8,}|AKIA[0-9A-Z]{16}|xox[bpas]-[\w-]{8,})\b"),
)


def _secret_hits(value: object) -> bool:
    return isinstance(value, str) and any(pattern.search(value) for pattern in _SECRET_PATTERNS)


def _is_self_invalidating(path: object) -> bool:
    if not isinstance(path, str):
        return False
    name = Path(path).name
    if name.startswith("CHANGELOG") and name.endswith(".md"):
        return True
    return path.startswith(
        (".agent/reviews/", ".agent/archive/reviews/", ".agent/audit/records/", ".agent/audit/reports/")
    ) or path == ".agent/audit/report.md"


def _list_value(
    diags: list[Diagnostic], file: str, ident: str, obj: dict[str, object], key: str
) -> list[object]:
    value = obj.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        _diag(diags, file, ident, key, f"{key} must be a list")
        return []
    return list(value)


def _diag(diags: list[Diagnostic], file: str, ident: str, value: object, action: str) -> None:
    diags.append(Diagnostic(file=file, id=ident or "-", value=str(value), action=action))


def _sort_diags(diags: list[Diagnostic]) -> list[Diagnostic]:
    unique = sorted({(d.file, d.id, d.value, d.action) for d in diags})
    return [Diagnostic(file=f, id=i, value=v, action=a) for f, i, v, a in unique]


def _taxonomy_codes(registry: RegistryData) -> list[str]:
    codes: list[str] = []
    if isinstance(registry.taxonomy, dict):
        for item in registry.taxonomy.get("audits") or []:
            if isinstance(item, dict) and isinstance(item.get("code"), str):
                codes.append(item["code"])
    return codes


def _repository_name(root: Path) -> str:
    try:
        from .inventory import _git_bytes

        url = _git_bytes(root, ["remote", "get-url", "origin"]).decode("utf-8", errors="replace").strip()
    except GitEvidenceError:
        return "unknown"
    url = url.removesuffix(".git")
    for prefix in ("https://github.com/", "https://git.archolith.dev/", "http://github.com/"):
        if url.startswith(prefix):
            return url[len(prefix):]
    if url.startswith("git@") and ":" in url:
        return url.split(":", 1)[1]
    return url or "unknown"


def load_records(inventory: Inventory) -> LoadedRecords:
    loaded = LoadedRecords()
    paths = sorted(
        path for path in inventory.tracked
        if path.startswith(RECORDS_PREFIX) and path.endswith(".json")
    )
    prefetch_tracked(inventory, paths)
    for rel in paths:
        try:
            text = read_tracked_text(inventory, rel)
        except GitEvidenceError as exc:
            _diag(loaded.load_diags, rel, "-", rel, f"Restore the tracked record file or stage its deletion ({exc})")
            loaded.records.append(EvidenceRecord(path=rel))
            continue
        try:
            obj = _strict_loads(text)
        except (ValueError, json.JSONDecodeError) as exc:
            _diag(loaded.load_diags, rel, "-", exc, "Fix the JSON record (duplicate keys and syntax errors are rejected)")
            loaded.records.append(EvidenceRecord(path=rel))
            continue
        loaded.records.append(EvidenceRecord(path=rel, data=obj if isinstance(obj, dict) else None))
        if not isinstance(obj, dict):
            _diag(loaded.load_diags, rel, "-", type(obj).__name__, "Record must be a JSON object")
    loaded.load_diags = _sort_diags(loaded.load_diags)
    return loaded


def _check_record_fields(diags: list[Diagnostic], file: str, ident: str, obj: dict[str, object]) -> None:
    for key in sorted(obj):
        if key not in RECORD_FIELDS:
            _diag(diags, file, ident, key, "Remove unexpected field (record schema allows only the documented fields)")
    for key in sorted(RECORD_REQUIRED):
        if key not in obj:
            _diag(diags, file, ident, key, "Add the required field")


def _valid_scope(value: object, audits: set[str]) -> bool:
    return (
        isinstance(value, list) and bool(value)
        and all(isinstance(code, str) and code in audits for code in value)
        and len(set(value)) == len(value)
    )


def _shared_files(unit: dict[str, object]) -> set[str]:
    return {path for key in ("owns", "watches", "tests") for path in registry_string_list(unit.get(key))}


def _evidence_blobs(evidence: object) -> dict[str, object]:
    """Map evidence.files paths to their declared blobs (first entry wins)."""
    blobs: dict[str, object] = {}
    files = evidence.get("files") if isinstance(evidence, dict) else None
    if not isinstance(files, list):
        return blobs
    for item in files:
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            blobs.setdefault(str(item["path"]), item.get("blob"))
    return blobs


def _unwired_symbol_parts(value: object) -> tuple[str, str] | None:
    if not isinstance(value, str) or value.count("#") != 1:
        return None
    path, _, name = value.partition("#")
    if not path or not UNWIRED_NAME_RE.match(name):
        return None
    return path, name


def _symbols_at_blob(root: Path, blob: str, cache: dict[str, set[str] | None]) -> set[str] | None:
    """Symbols of a reviewed blob; None when the blob cannot be read or parsed."""
    if blob not in cache:
        try:
            source = _git_bytes(root, ["cat-file", "-p", blob]).decode("utf-8")
            cache[blob] = _collect_symbols(source)
        except (GitEvidenceError, SyntaxError, ValueError):
            cache[blob] = None
    return cache[blob]


def _check_unwired_symbol(
    diags: list[Diagnostic],
    rel: str,
    ident: str,
    symbol: object,
    blobs: dict[str, object],
    root: Path,
    blob_cache: dict[str, set[str] | None],
) -> None:
    parts = _unwired_symbol_parts(symbol)
    if parts is None:
        _diag(diags, rel, ident, symbol, "symbol must be <path>#<name> or <path>#<Class>.<method> with exactly one '#'")
        return
    path, name = parts
    reason = _path_format_reason(path, suffix=".py", prefix="src/")
    if reason:
        _diag(diags, rel, ident, symbol, f"Fix the unwired symbol path: {reason}")
        return
    if path not in blobs:
        _diag(diags, rel, ident, symbol, "Unwired symbol path must be one of this record's evidence.files paths")
        return
    blob = blobs[path]
    if not (isinstance(blob, str) and SHA1_RE.match(blob)):
        return
    symbols = _symbols_at_blob(root, blob, blob_cache)
    if symbols is not None and name not in symbols:
        _diag(
            diags, rel, ident, symbol,
            f"Symbol not found in {path} as reviewed (blob {blob}); list only symbols that exist at the reviewed commit",
        )


def _check_unwired_reachability(
    diags: list[Diagnostic],
    rel: str,
    ident: str,
    item: dict[str, object],
    known_reachability: list[object] | None,
) -> None:
    reach = item.get("reachability")
    if not isinstance(reach, str):
        _diag(diags, rel, ident, reach, "reachability must be a reachability value from taxonomy.json")
    elif reach in UNWIRED_WIRED:
        _diag(
            diags, rel, ident, reach,
            f"reachability must not be a wired value ({', '.join(UNWIRED_WIRED)}); those symbols are already reachable",
        )
    elif known_reachability is not None and reach not in known_reachability:
        _diag(diags, rel, ident, reach, "reachability must be one of the values defined in taxonomy.json")


def _validate_unwired_code(
    diags: list[Diagnostic],
    rel: str,
    ident: str,
    obj: dict[str, object],
    registry: RegistryData,
    audit_set: set[str],
    root: Path,
    blob_cache: dict[str, set[str] | None],
) -> None:
    if "unwired_code" not in obj:
        return
    raw = obj["unwired_code"]
    if not isinstance(raw, list):
        _diag(diags, rel, ident, "unwired_code", "unwired_code must be a list of unwired-code entries")
        return
    if "A01" not in audit_set:
        _diag(diags, rel, ident, "unwired_code", "unwired_code requires audit A01 in the record's audits; add A01 or drop the field")
    if obj.get("unit") is None:
        _diag(diags, rel, ident, "unwired_code", "unwired_code belongs on a unit record; the report does not read it from end-to-end records")
    taxonomy = registry.taxonomy
    reach_values = taxonomy.get("reachability") if isinstance(taxonomy, dict) else None
    known_reachability = reach_values if isinstance(reach_values, list) else None
    blobs = _evidence_blobs(obj.get("evidence"))
    seen_symbols: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            _diag(diags, rel, ident, item, "Each unwired_code entry must be an object")
            continue
        for key in sorted(item):
            if key not in UNWIRED_ITEM_FIELDS:
                _diag(diags, rel, ident, key, "Remove unexpected unwired_code field")
        for key in sorted(UNWIRED_ITEM_FIELDS):
            if key not in item:
                _diag(diags, rel, ident, key, "Add the required unwired_code field")
        symbol = item.get("symbol")
        if isinstance(symbol, str):
            if symbol in seen_symbols:
                _diag(diags, rel, ident, symbol, "Remove the duplicate unwired_code symbol from this record")
            seen_symbols.add(symbol)
        _check_unwired_symbol(diags, rel, ident, symbol, blobs, root, blob_cache)
        _check_unwired_reachability(diags, rel, ident, item, known_reachability)
        for field_name in ("evidence", "reason"):
            if not _is_nonempty_str(item.get(field_name)):
                _diag(diags, rel, ident, field_name, f"Give every unwired_code entry a nonempty {field_name}")
        disposition = item.get("disposition")
        if disposition not in UNWIRED_DISPOSITIONS:
            _diag(diags, rel, ident, disposition, f"disposition must be one of {', '.join(UNWIRED_DISPOSITIONS)}")
        elif disposition == "remove" and item.get("reachability") == "UNKNOWN":
            _diag(
                diags, rel, ident, disposition,
                "Disposition 'remove' is rejected with reachability UNKNOWN: a failed search alone never justifies removal",
            )


def validate_records(inventory: Inventory, registry: RegistryData, loaded: LoadedRecords) -> list[Diagnostic]:
    diags: list[Diagnostic] = list(loaded.load_diags)
    codes = set(_taxonomy_codes(registry))
    by_uuid: dict[str, EvidenceRecord] = {}
    finding_definitions: dict[str, tuple[str, str, str]] = {}
    blob_cache: dict[str, set[str] | None] = {}

    for record in loaded.records:
        rel = record.path
        obj = record.data
        if obj is None:
            continue
        raw_uuid = obj.get("review_uuid") if isinstance(obj.get("review_uuid"), str) else "-"
        ident = str(raw_uuid)
        _check_record_fields(diags, rel, ident, obj)
        if "schema" in obj and not (type(obj["schema"]) is int and obj["schema"] == 1):
            _diag(diags, rel, ident, obj["schema"], "Set schema to 1; unknown schema versions are rejected")
        if not _is_uuid(obj.get("review_uuid")):
            _diag(diags, rel, ident, obj.get("review_uuid"), "review_uuid must be a canonical lowercase UUID")
        else:
            stem = Path(rel).name[: -len(".json")]
            if stem != obj["review_uuid"]:
                _diag(diags, rel, ident, stem, "Record filename must be <review_uuid>.json")
            if obj["review_uuid"] in by_uuid:
                _diag(diags, rel, ident, obj["review_uuid"], "Duplicate review UUID; each record file must declare a unique UUID")
            else:
                by_uuid[obj["review_uuid"]] = record
        for field_name in ("reviewer", "repository"):
            if not _is_nonempty_str(obj.get(field_name)):
                _diag(diags, rel, ident, field_name, f"Give the record a nonempty {field_name}")
        reviewed_at = obj.get("reviewed_at")
        valid_date = isinstance(reviewed_at, str) and bool(
            re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", reviewed_at)
        )
        if valid_date:
            try:
                datetime.strptime(str(reviewed_at), "%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                valid_date = False
        if not valid_date:
            _diag(diags, rel, ident, reviewed_at, "reviewed_at must be a UTC timestamp like 2026-12-11T09:30:00Z")
        if not (isinstance(obj.get("reviewed_commit"), str) and SHA1_RE.match(str(obj["reviewed_commit"]))):
            _diag(diags, rel, ident, obj.get("reviewed_commit"), "reviewed_commit must be the full 40-hex commit SHA")
        unit = obj.get("unit")
        e_path = obj.get("end_to_end_path")
        if (unit is None) == (e_path is None):
            _diag(diags, rel, ident, "unit/end_to_end_path", "Set exactly one of unit or end_to_end_path")
        elif unit is not None and not (isinstance(unit, str) and UNIT_ID_RE.match(unit)):
            _diag(diags, rel, ident, unit, "unit must match Sx.y.z")
        elif e_path is not None and not (isinstance(e_path, str) and E_PATH_RE.match(e_path)):
            _diag(diags, rel, ident, e_path, "end_to_end_path must match Exx")

        audits_raw = obj.get("audits") if isinstance(obj.get("audits"), list) else []
        if not audits_raw:
            _diag(diags, rel, ident, "audits", "A record must cover at least one audit code")
        audit_set: set[str] = set()
        for code in audits_raw:
            if not isinstance(code, str) or not AUDIT_CODE_RE.match(code):
                _diag(diags, rel, ident, code, "Audits must be audit codes such as A01 or X01")
                continue
            if code in audit_set:
                _diag(diags, rel, ident, code, "Remove the duplicate audit code")
            audit_set.add(code)
            if codes and code not in codes:
                _diag(diags, rel, ident, code, "Audit code is not defined in taxonomy.json")
        method = obj.get("method_version")
        if not (type(method) is int and method >= 1):
            _diag(diags, rel, ident, method, "method_version must be a positive integer")
        for field_name in ("prior_review_uuid", "supersedes_review_uuid"):
            value = obj.get(field_name)
            if value is not None and not _is_uuid(value):
                _diag(diags, rel, ident, value, f"{field_name} must be a canonical UUID or null")
            elif value is not None and value == obj.get("review_uuid"):
                _diag(diags, rel, ident, value, f"A record must not reference itself as {field_name}")
        if not isinstance(obj.get("scope_notes"), str):
            _diag(diags, rel, ident, "scope_notes", "scope_notes must be a string (empty when there is nothing to note)")

        exclusion_set: set[str] = set()
        for item in _list_value(diags, rel, ident, obj, "exclusions"):
            if not isinstance(item, dict):
                _diag(diags, rel, ident, item, "Each exclusion must be an object with audit and reason")
                continue
            for key in sorted(item):
                if key not in {"audit", "reason"}:
                    _diag(diags, rel, ident, key, "Remove unexpected exclusion field")
            code = item.get("audit")
            if not isinstance(code, str) or not AUDIT_CODE_RE.match(code):
                _diag(diags, rel, ident, code, "Exclusion audit must be an audit code such as A04 or X01")
                continue
            if codes and code not in codes:
                _diag(diags, rel, ident, code, "Exclusion audit code is not defined in taxonomy.json")
            if code in exclusion_set:
                _diag(diags, rel, ident, code, "Remove the duplicate exclusion")
            exclusion_set.add(code)
            if not _is_nonempty_str(item.get("reason")):
                _diag(diags, rel, ident, code, "Every exclusion needs a nonempty reason (no silent N/A)")
        for code in sorted(audit_set & exclusion_set):
            _diag(diags, rel, ident, code, "An audit cannot be both reviewed and excluded in one record")

        verdict_codes: set[str] = set()
        verdict_values: list[str] = []
        for item in _list_value(diags, rel, ident, obj, "verdicts"):
            if not isinstance(item, dict):
                _diag(diags, rel, ident, item, "Each verdict must be an object with audit and verdict")
                continue
            for key in sorted(item):
                if key not in {"audit", "verdict", "notes"}:
                    _diag(diags, rel, ident, key, "Remove unexpected verdict field")
            code = item.get("audit")
            if not isinstance(code, str) or not AUDIT_CODE_RE.match(code):
                _diag(diags, rel, ident, code, "Verdict audit must be an audit code such as A01")
                continue
            verdict_codes.add(code)
            if isinstance(item.get("verdict"), str):
                verdict_values.append(str(item["verdict"]))
            if item.get("verdict") not in VERDICTS:
                _diag(diags, rel, ident, item.get("verdict"), f"verdict must be one of {', '.join(VERDICTS)}")
            if "notes" in item and not isinstance(item["notes"], str):
                _diag(diags, rel, ident, code, "Verdict notes must be a string")
        if verdict_codes != audit_set:
            _diag(
                diags, rel, ident, ",".join(sorted(verdict_codes)),
                "Verdicts must cover exactly the record audits list; add a verdict for each assigned audit",
            )
        if verdict_values and all(v == "not_run" for v in verdict_values):
            _diag(
                diags, rel, ident, ",".join(sorted(verdict_codes)),
                "Record at least one completed verdict (pass, fail or blocked); all-not_run records cannot be filed",
            )

        evidence = obj.get("evidence")
        if not isinstance(evidence, dict):
            _diag(diags, rel, ident, "evidence", "evidence must be an object with files and digests")
        else:
            for key in sorted(evidence):
                if key not in EVIDENCE_FIELDS:
                    _diag(diags, rel, ident, key, "Remove unexpected evidence field")
            for key in sorted(EVIDENCE_FIELDS):
                if key not in evidence:
                    _diag(diags, rel, ident, key, "Add the required evidence field")
            seen_paths: set[str] = set()
            for item in _list_value(diags, rel, ident, evidence, "files"):
                if not isinstance(item, dict):
                    _diag(diags, rel, ident, item, "Each evidence file must be an object with path and blob")
                    continue
                for key in sorted(item):
                    if key not in {"path", "blob", "audits"}:
                        _diag(diags, rel, ident, key, "Remove unexpected evidence-file field")
                path = item.get("path")
                if "audits" in item:
                    if not isinstance(unit, str) or not _valid_scope(item["audits"], audit_set):
                        _diag(diags, rel, ident, path, "Scope extra files to a nonempty, unique subset of the unit review's audits")
                    elif unit in registry.units_by_id:
                        definition = registry.units_by_id[unit]
                        if (evidence.get("unit_definition_digest") == unit_definition_digest(definition)
                                and isinstance(path, str) and path in _shared_files(definition)):
                            _diag(diags, rel, ident, path, "Required unit evidence must stay shared")
                reason = _path_format_reason(path)
                if reason:
                    _diag(diags, rel, ident, path, f"Fix the evidence path: {reason}")
                elif _is_self_invalidating(path):
                    _diag(diags, rel, ident, path, "Remove self-invalidating path from evidence.files (changelogs, reviews, records and generated reports change when a record is filed)")
                elif path in seen_paths:
                    _diag(diags, rel, ident, path, "Remove the duplicate evidence file")
                else:
                    seen_paths.add(str(path))
                blob = item.get("blob")
                if not (isinstance(blob, str) and SHA1_RE.match(blob)):
                    _diag(diags, rel, ident, path, "Evidence blob must be a full 40-hex Git blob ID")
            unit_digest = evidence.get("unit_definition_digest")
            if unit_digest is not None and not (isinstance(unit_digest, str) and SHA256_RE.match(unit_digest)):
                _diag(diags, rel, ident, unit_digest, "unit_definition_digest must be a SHA-256 hex digest or null")
            tax_digest = evidence.get("taxonomy_digest")
            if not (isinstance(tax_digest, str) and SHA256_RE.match(tax_digest)):
                _diag(diags, rel, ident, tax_digest, "taxonomy_digest must be a SHA-256 hex digest")
            for item in _list_value(diags, rel, ident, evidence, "observed_callers"):
                reason = _path_format_reason(item, suffix=".py")
                if reason:
                    _diag(diags, rel, ident, item, f"Fix the observed caller path: {reason}")
            for field_name in ("configurations", "contracts_checked"):
                values = evidence.get(field_name)
                if not isinstance(values, list) or any(not _is_nonempty_str(v) for v in values):
                    _diag(diags, rel, ident, field_name, f"{field_name} must be a list of nonempty strings (no credentials or user data)")
            for item in _list_value(diags, rel, ident, evidence, "test_results"):
                if isinstance(item, dict):
                    for key in sorted(item):
                        if key not in {"command", "result", "verification"}:
                            _diag(diags, rel, ident, key, "Remove unexpected test-result field")
                    if "verification" in item:
                        allowed = {"pass": ("verified-local", "verified-ci"), "not_run": ("blocked",)}
                        if item["verification"] not in allowed.get(str(item.get("result")), ()):
                            _diag(diags, rel, ident, "verification", "Verification must agree with the test result")
                if not isinstance(item, dict) or not _is_nonempty_str(item.get("command")) or item.get("result") not in ("pass", "fail", "not_run"):
                    _diag(diags, rel, ident, item.get("command") if isinstance(item, dict) else item, "Each test result needs a command and a result of pass, fail or not_run")

        _validate_unwired_code(diags, rel, ident, obj, registry, audit_set, inventory.root, blob_cache)

        for item in _list_value(diags, rel, ident, obj, "findings"):
            if not isinstance(item, dict):
                _diag(diags, rel, ident, item, "Each finding must be an object")
                continue
            for key in sorted(item):
                if key not in {"finding_id", "audit", "status", "summary", "resolution_review_uuid"}:
                    _diag(diags, rel, ident, key, "Remove unexpected finding field")
            fid = item.get("finding_id")
            match = FINDING_ID_RE.match(fid) if isinstance(fid, str) else None
            if not match:
                _diag(diags, rel, ident, fid, "finding_id must be <review-uuid>/Fxx using the originating record UUID")
                continue
            audit = item.get("audit")
            summary = item.get("summary")
            definition = (str(audit), str(summary))
            if fid in finding_definitions and finding_definitions[fid] != definition:
                _diag(diags, rel, ident, fid, "Finding ID already defined with a different audit/summary; finding IDs are stable and never redefined")
            finding_definitions[fid] = definition
            if item.get("status") not in FINDING_STATUSES:
                _diag(diags, rel, ident, item.get("status"), "Finding status must be open or resolved")
            if not _is_nonempty_str(summary):
                _diag(diags, rel, ident, fid, "Every finding needs a nonempty summary")
            resolution = item.get("resolution_review_uuid")
            if item.get("status") == "resolved" and resolution != obj.get("review_uuid"):
                _diag(diags, rel, ident, fid, "A resolved finding's resolution_review_uuid must equal the filing record UUID (the resolving record)")
            if item.get("status") == "open" and resolution is not None:
                _diag(diags, rel, ident, fid, "An open finding must have a null resolution_review_uuid")

        unknowns = obj.get("unknowns")
        if not isinstance(unknowns, list) or any(not _is_nonempty_str(v) for v in unknowns):
            _diag(diags, rel, ident, "unknowns", "unknowns must be a list of nonempty strings")
        linked = obj.get("linked_review_path")
        if linked is not None and not (
            isinstance(linked, str)
            and linked.endswith(".md")
            and (linked.startswith(".agent/reviews/") or linked.startswith(".agent/archive/reviews/"))
        ):
            _diag(diags, rel, ident, linked, "linked_review_path must be null or a .md path under .agent/reviews/ (archive moves keep the UUID)")

    known_uuids = set(by_uuid)
    for record in loaded.records:
        obj = record.data
        if not obj:
            continue
        ident = str(obj.get("review_uuid") or "-")
        for field_name in ("prior_review_uuid", "supersedes_review_uuid"):
            target = obj.get(field_name)
            if _is_uuid(target) and target not in known_uuids:
                _diag(loaded.load_diags, record.path, ident, target, f"Attach the {field_name} record or fix the link; dangling record links are rejected")
        for item in obj.get("findings") if isinstance(obj.get("findings"), list) else []:
            if not isinstance(item, dict):
                continue
            fid = item.get("finding_id")
            match = FINDING_ID_RE.match(fid) if isinstance(fid, str) else None
            if not match:
                continue
            origin = by_uuid.get(match.group(1))
            if origin is None or origin.data is None:
                _diag(diags, record.path, ident, fid, "Finding origin record does not exist among loaded records")
            elif item.get("audit") not in registry_string_list(origin.data.get("audits")):
                _diag(diags, record.path, ident, fid, "Finding audit must be one of the origin record's audits")
        supersedes = obj.get("supersedes_review_uuid")
        if _is_uuid(supersedes) and supersedes in by_uuid and by_uuid[supersedes].data is not None:
            target_data = by_uuid[supersedes].data
            assert target_data is not None
            if (obj.get("unit"), obj.get("end_to_end_path")) != (
                target_data.get("unit"),
                target_data.get("end_to_end_path"),
            ):
                _diag(diags, record.path, ident, supersedes, "Superseding record must share the same unit/E path as its supersede target")
            elif not (
                set(registry_string_list(obj.get("audits")))
                & set(registry_string_list(target_data.get("audits")))
            ):
                _diag(diags, record.path, ident, supersedes, "Superseding record must share at least one audit with its supersede target")
            if (
                "unwired_code" in target_data
                and "unwired_code" not in obj
                and "A01" in set(registry_string_list(obj.get("audits")))
                and "A01" in set(registry_string_list(target_data.get("audits")))
            ):
                _diag(
                    diags, record.path, ident, supersedes,
                    "Superseding record must carry unwired_code too (use [] when nothing is left); entries silently drop out of the report otherwise",
                )
        free_text: list[tuple[str, object]] = [
            ("reviewer", obj.get("reviewer")),
            ("scope_notes", obj.get("scope_notes")),
        ]
        for item in obj.get("verdicts") if isinstance(obj.get("verdicts"), list) else []:
            if isinstance(item, dict):
                free_text.append(("verdicts.notes", item.get("notes")))
        for item in obj.get("findings") if isinstance(obj.get("findings"), list) else []:
            if isinstance(item, dict):
                free_text.append(("findings.summary", item.get("summary")))
        for item in obj.get("unknowns") if isinstance(obj.get("unknowns"), list) else []:
            free_text.append(("unknowns", item))
        for item in obj.get("unwired_code") if isinstance(obj.get("unwired_code"), list) else []:
            if isinstance(item, dict):
                free_text.append(("unwired_code.evidence", item.get("evidence")))
                free_text.append(("unwired_code.reason", item.get("reason")))
        evidence_obj = obj.get("evidence") if isinstance(obj.get("evidence"), dict) else {}
        for field_name in ("configurations", "contracts_checked"):
            for item in evidence_obj.get(field_name) if isinstance(evidence_obj.get(field_name), list) else []:
                free_text.append((f"evidence.{field_name}", item))
        for item in evidence_obj.get("test_results") if isinstance(evidence_obj.get("test_results"), list) else []:
            if isinstance(item, dict):
                free_text.append(("evidence.test_results.command", item.get("command")))
        for field_name in sorted({name for name, value in free_text if _secret_hits(value)}):
            _diag(diags, record.path, ident, field_name, "Remove credential-like content (token/password/email pattern) from record free-text fields; never store credential values in records")

    # Evidence completeness against the unit definition at the reviewed commit.
    inv_cache: dict[str, Inventory | None] = {}
    reg_cache: dict[str, RegistryData | None] = {}
    for record in loaded.records:
        obj = record.data
        if not obj:
            continue
        unit_id = obj.get("unit")
        sha = obj.get("reviewed_commit")
        if not isinstance(unit_id, str) or not isinstance(sha, str) or not SHA1_RE.match(sha):
            continue
        ident = str(obj.get("review_uuid") or "-")
        if sha not in reg_cache:
            hist_inv = _historical_inventory(inventory, sha, inv_cache)
            try:
                reg_cache[sha] = load_registry(hist_inv) if hist_inv is not None else None
            except GitEvidenceError:
                reg_cache[sha] = None
        hist_reg = reg_cache[sha]
        if hist_reg is None:
            _diag(diags, record.path, ident, sha, "Cannot verify evidence completeness: registry unavailable at reviewed_commit")
            continue
        hist_unit = hist_reg.units_by_id.get(unit_id)
        if hist_unit is None:
            _diag(diags, record.path, ident, unit_id, "Unit is not defined in the registry at reviewed_commit")
            continue
        required = (
            set(registry_string_list(hist_unit.get("owns")))
            | set(registry_string_list(hist_unit.get("watches")))
            | set(registry_string_list(hist_unit.get("tests")))
        )
        ev = obj.get("evidence") if isinstance(obj.get("evidence"), dict) else {}
        have = {
            str(item.get("path"))
            for item in (ev.get("files") if isinstance(ev.get("files"), list) else [])
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        }
        for missing in sorted(required - have):
            _diag(diags, record.path, ident, missing, "Evidence must include every owns/watches/tests path of the unit at reviewed_commit")
        digest = ev.get("unit_definition_digest")
        if isinstance(digest, str) and SHA256_RE.match(digest) and digest != unit_definition_digest(hist_unit):
            _diag(diags, record.path, ident, digest, "unit_definition_digest does not match the unit definition at reviewed_commit; re-snapshot at that commit")
    diags.extend(loaded.load_diags)

    # Supersede cycles over record UUIDs.
    graph: dict[str, str] = {}
    for record in loaded.records:
        data = record.data
        if data and _is_uuid(data.get("review_uuid")) and _is_uuid(data.get("supersedes_review_uuid")):
            graph[str(data["review_uuid"])] = str(data["supersedes_review_uuid"])
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        nxt = graph.get(node)
        if nxt in graph:
            if state.get(nxt) == 1:
                cycle = stack[stack.index(nxt):] + [nxt]
                _diag(diags, RECORDS_PREFIX, node, "->".join(cycle), "Break the supersede cycle; records form a chain, never a loop")
            elif state.get(nxt, 0) == 0:
                visit(nxt)
        stack.pop()
        state[node] = 2

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            visit(node)
    return _sort_diags(diags)


def _blob_oid(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def build_snapshot(
    inventory: Inventory,
    registry: RegistryData,
    unit_id: str,
    audits: list[str],
    extra_evidence: list[str] | None = None,
    *,
    scoped_evidence: dict[str, list[str]] | None = None,
) -> dict[str, object]:
    """Print-ready record template for one unit at this inventory snapshot.

    The template is deliberately inert: verdicts are ``not_run`` placeholders
    and reviewer/date must be completed by the human reviewer. Snapshot the
    clean reviewed commit (``--ref``) before filing the record on top of it.
    """
    unit = registry.units_by_id[unit_id]
    shared = _shared_files(unit) | set(extra_evidence or [])
    scopes = scoped_evidence or {}
    for path, codes in scopes.items():
        if path in shared:
            raise GitEvidenceError(f"cannot narrow shared evidence: {path}")
        if not _valid_scope(codes, set(audits)):
            raise GitEvidenceError(f"invalid audit scope for {path}: choose codes from --audit")
    evidence_paths = sorted(shared | set(scopes))
    files: list[dict[str, object]] = []
    for path in evidence_paths:
        if _is_self_invalidating(path):
            raise GitEvidenceError(f"evidence path is self-invalidating and cannot be fingerprinted: {path}")
        blob = inventory.blobs.get(path)
        if blob is None:
            raise GitEvidenceError(f"evidence path is not tracked in this snapshot: {path}")
        item: dict[str, object] = {"path": path, "blob": blob}
        if path in scopes:
            item["audits"] = sorted(scopes[path])
        files.append(item)
    reviewed_commit = inventory.ref or try_resolve_ref(inventory.root, "HEAD")
    if reviewed_commit is None:
        raise GitEvidenceError("cannot resolve HEAD for the snapshot reviewed_commit")
    unknowns: list[str] = []
    if inventory.ref is None:
        for path in evidence_paths:
            full = inventory.root / Path(path)
            if not full.exists():
                unknowns.append(f"evidence file missing in working tree: {path}")
            elif _blob_oid(full.read_bytes()) != inventory.blobs.get(path):
                unknowns.append(
                    f"working tree differs from index for {path}; re-snapshot at --ref {reviewed_commit} for authoritative blobs"
                )
    importers = static_importers(inventory, registry_string_list(unit.get("owns")))
    exclusions = [
        {"audit": item["audit"], "reason": item["reason"]}
        for item in (unit.get("exclusions") or [])
        if isinstance(item, dict) and isinstance(item.get("audit"), str) and isinstance(item.get("reason"), str)
    ]
    return {
        "schema": 1,
        "review_uuid": str(uuid.uuid4()),
        "reviewer": "",
        "reviewed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "repository": _repository_name(inventory.root),
        "reviewed_commit": reviewed_commit,
        "unit": unit_id,
        "end_to_end_path": None,
        "audits": list(audits),
        "method_version": METHOD_VERSION,
        "prior_review_uuid": None,
        "supersedes_review_uuid": None,
        "scope_notes": f"Snapshot template for {unit_id}; complete verdicts, findings and unknowns before filing.",
        "exclusions": exclusions,
        "verdicts": [{"audit": code, "verdict": "not_run", "notes": ""} for code in audits],
        "evidence": {
            "files": files,
            "unit_definition_digest": unit_definition_digest(unit),
            "taxonomy_digest": taxonomy_digest(registry.taxonomy),
            "observed_callers": sorted({p for paths in importers.values() for p in paths}),
            "configurations": [],
            "contracts_checked": [],
            "test_results": [],
        },
        "findings": [],
        "unknowns": unknowns,
        "linked_review_path": None,
    }


def registry_string_list(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _historical_inventory(
    inventory: Inventory, sha: str, cache: dict[str, Inventory | None]
) -> Inventory | None:
    if sha not in cache:
        try:
            cache[sha] = build_inventory(inventory.root, ref=sha)
        except GitEvidenceError:
            cache[sha] = None
    return cache[sha]


def _record_freshness(
    inventory: Inventory,
    registry: RegistryData,
    record: dict[str, object],
    unit_obj: dict[str, object] | None,
    current_callers: set[str] | None,
    cache: dict[str, Inventory | None],
    registries: dict[str, RegistryData],
    shallow: bool = False,
    unrelated: frozenset[str] = frozenset(),
) -> tuple[str, list[str]]:
    if shallow:
        return "unknown", ["repository is shallow; reviewed-commit proof unavailable"]
    sha = str(record.get("reviewed_commit") or "")
    historical = _historical_inventory(inventory, sha, cache) if SHA1_RE.match(sha) else None
    if historical is None:
        return "unknown", [f"reviewed commit unavailable: {sha}"]
    try:
        if sha not in registries:
            registries[sha] = load_registry(historical)
        hist_registry = registries[sha]
    except GitEvidenceError:
        return "unknown", [f"reviewed commit {sha} predates the audit registry; historical proof unavailable"]
    unknown_reasons: list[str] = []
    stale_reasons: list[str] = []
    if record.get("method_version") != METHOD_VERSION:
        stale_reasons.append(f"method version changed: record {record.get('method_version')} != current {METHOD_VERSION}")
    evidence = record.get("evidence") if isinstance(record.get("evidence"), dict) else {}
    if evidence.get("taxonomy_digest") != taxonomy_digest(registry.taxonomy):
        stale_reasons.append("taxonomy digest changed")
    if unit_obj is not None and evidence.get("unit_definition_digest") != unit_definition_digest(unit_obj):
        stale_reasons.append("unit definition changed")
    record_unit = record.get("unit") if isinstance(record.get("unit"), str) else None
    hist_unit = hist_registry.units_by_id.get(str(record_unit)) if record_unit else None
    required = _shared_files(hist_unit) if hist_unit is not None else set()
    if hist_unit is not None:
        have = {
            str(item.get("path"))
            for item in (evidence.get("files") if isinstance(evidence.get("files"), list) else [])
            if isinstance(item, dict) and isinstance(item.get("path"), str)
        }
        for missing in sorted(required - have):
            unknown_reasons.append(f"evidence incomplete at reviewed commit: missing {missing}")
    for item in evidence.get("files") or []:
        if not isinstance(item, dict):
            continue
        path, blob = str(item.get("path")), str(item.get("blob"))
        if historical.blobs.get(path) != blob:
            unknown_reasons.append(f"evidence blob for {path} does not match reviewed commit {sha}")
        # Always verify historical proof, even for another check's extra file.
        if "audits" in item and (hist_unit is None or path in required or
                not _valid_scope(item["audits"], set(registry_string_list(record.get("audits"))))):
            unknown_reasons.append(f"invalid evidence scope: {path}")
        elif path in unrelated:
            continue
        if path not in inventory.tracked:
            stale_reasons.append(f"evidence file missing: {path}")
        elif inventory.blobs.get(path) != blob:
            stale_reasons.append(f"evidence file changed: {path}")
        elif inventory.ref is None:
            # Local run: the evaluated tree is the working tree, so an
            # unstaged edit must not read as current via the index blob.
            try:
                disk_blob: str | None = _blob_oid((inventory.root / Path(path)).read_bytes())
            except OSError:
                disk_blob = None
            if disk_blob is None:
                stale_reasons.append(f"evidence file missing in working tree: {path}")
            elif disk_blob != blob:
                stale_reasons.append(f"evidence file changed in working tree: {path}")
    if current_callers is not None:
        recorded = set(registry_string_list(evidence.get("observed_callers")))
        for path in sorted(current_callers - recorded):
            stale_reasons.append(f"new caller: {path}")
        for path in sorted(recorded - current_callers):
            stale_reasons.append(f"caller removed: {path}")
    if unknown_reasons:
        return "unknown", unknown_reasons
    if stale_reasons:
        return "stale", stale_reasons
    return "current", []


def _governing_record(records: list[dict[str, object]], audit: str) -> tuple[dict[str, object] | None, str | None]:
    covering = [r for r in records if audit in registry_string_list(r.get("audits"))]
    if not covering:
        return None, None
    superseded = {str(r["supersedes_review_uuid"]) for r in covering if r.get("supersedes_review_uuid")}
    maximal = [r for r in covering if str(r.get("review_uuid")) not in superseded]
    if len(maximal) > 1:
        competing = ",".join(sorted(str(r.get("review_uuid")) for r in maximal))
        return None, f"competing records with no superseding link: {competing}"
    return maximal[0], None


def competing_records(records: list[dict[str, object]]) -> list[str]:
    """One line per unit or E path and audit where no single record governs."""
    by_scope: dict[str, list[dict[str, object]]] = {}
    for record in records:
        by_scope.setdefault(str(record.get("unit") or record.get("end_to_end_path")), []).append(record)
    lines: list[str] = []
    for scope, scoped in sorted(by_scope.items()):
        for audit in sorted({code for r in scoped for code in registry_string_list(r.get("audits"))}):
            reason = _governing_record(scoped, audit)[1]
            if reason:
                lines.append(f"{scope} {audit}: {reason}")
    return lines


UNWIRED_ENTRY_FIELDS = ("symbol", "reachability", "evidence", "disposition", "reason")


def _unwired_entry(
    unit_id: str, governing: dict[str, object], state: str, item: dict[str, object]
) -> dict[str, object]:
    entry: dict[str, object] = {
        "unit": unit_id,
        "review_uuid": governing.get("review_uuid"),
        "state": state,
    }
    for field_name in UNWIRED_ENTRY_FIELDS:
        entry[field_name] = item.get(field_name)
    return entry


def _unwired_sort_key(entry: dict[str, object]) -> tuple[str, str]:
    return str(entry.get("unit") or ""), str(entry.get("symbol") or "")


def compute_coverage(
    inventory: Inventory,
    registry: RegistryData,
    loaded: LoadedRecords,
    unit_ids: frozenset[str] | None = None,
) -> dict[str, object]:
    """Coverage for every unit, or only for ``unit_ids`` (a targeted report).

    A targeted run still scans every source file for callers and still reads every
    record (a finding can be resolved by another unit's record); it only narrows
    which units are evaluated and which entries are returned.
    """
    records = [r.data for r in loaded.records if isinstance(r.data, dict) and _is_uuid(r.data.get("review_uuid"))]
    selected = sorted(registry.units_by_id) if unit_ids is None else sorted(set(unit_ids) & set(registry.units_by_id))
    codes = _taxonomy_codes(registry)
    cache: dict[str, Inventory | None] = {}
    registries: dict[str, RegistryData] = {}
    freshness_cache: dict[tuple[str, str | None, frozenset[str]], tuple[str, list[str]]] = {}
    shallow = is_shallow_repository(inventory.root)
    callers_cache: dict[str, set[str]] = {}

    def callers_for(owns: list[str]) -> set[str]:
        missing = [p for p in owns if p not in callers_cache]
        if missing:
            for path, paths in static_importers(inventory, sorted(missing), include_owned=True).items():
                callers_cache[path] = set(paths)
            for path in missing:
                callers_cache.setdefault(path, set())
        result: set[str] = set()
        for path in owns:
            result.update(callers_cache.get(path, set()))
        return result - set(owns)  # as build_snapshot records them: a unit is not its own caller

    # One import graph for the whole report, not one per unit/finding.
    callers_for(
        sorted({p for uid in selected for p in registry_string_list(registry.units_by_id[uid].get("owns"))})
    )

    def freshness_for(
        record: dict[str, object], unit_id: str | None, callers: set[str] | None, audit: str | None,
    ) -> tuple[str, list[str]]:
        # Reuse the same evaluation for checks with identical input sets.
        evidence = record.get("evidence")
        files = evidence.get("files") if isinstance(evidence, dict) else None
        unrelated = frozenset(
            str(item.get("path")) for item in (files if isinstance(files, list) else [])
            if audit and isinstance(item, dict) and isinstance(item.get("audits"), list)
            and audit not in item["audits"]
        )
        key = (str(record.get("review_uuid")), unit_id, unrelated)
        if key not in freshness_cache:
            unit_obj = registry.units_by_id.get(unit_id) if unit_id else None
            freshness_cache[key] = _record_freshness(
                inventory, registry, record, unit_obj, callers, cache, registries, shallow=shallow, unrelated=unrelated
            )
        return freshness_cache[key]

    def cell_state(
        governing: dict[str, object], code: str, unit_id: str | None, callers: set[str] | None
    ) -> tuple[str, list[str]]:
        verdicts = governing.get("verdicts") if isinstance(governing.get("verdicts"), list) else []
        entry = next(
            (v for v in verdicts if isinstance(v, dict) and v.get("audit") == code),
            None,
        )
        verdict = (
            str(entry["verdict"])
            if entry is not None and isinstance(entry.get("verdict"), str)
            else "not_run"
        )
        if verdict in ("not_run", "blocked"):
            return "unknown", [f"verdict {verdict}; review not completed"]
        return freshness_for(governing, unit_id, callers, code)

    units_payload: list[dict[str, object]] = []
    unwired_entries: list[dict[str, object]] = []
    unwired_units_recorded = 0
    for unit_id in selected:
        unit = registry.units_by_id[unit_id]
        unit_records = [r for r in records if r.get("unit") == unit_id]
        unit_exclusions = {
            item["audit"]: str(item.get("reason") or "")
            for item in (unit.get("exclusions") or [])
            if isinstance(item, dict) and isinstance(item.get("audit"), str)
        }
        current_callers = callers_for(registry_string_list(unit.get("owns")))
        governing_current: list[dict[str, object]] = []
        cells: list[dict[str, object]] = []
        a01_governing: dict[str, object] | None = None
        a01_state: str | None = None
        for code in codes:
            governing, competing_reason = _governing_record(unit_records, code)
            if governing is None and competing_reason is None and code in unit_exclusions:
                cells.append(
                    {
                        "audit": code,
                        "state": "justified_na",
                        "review_uuid": None,
                        "reviewed_commit": None,
                        "reasons": [unit_exclusions[code]],
                    }
                )
                continue
            if governing is None and competing_reason is None:
                cells.append(
                    {"audit": code, "state": "never_reviewed", "review_uuid": None, "reviewed_commit": None, "reasons": []}
                )
                continue
            if governing is None:
                cells.append(
                    {
                        "audit": code,
                        "state": "unknown",
                        "review_uuid": None,
                        "reviewed_commit": None,
                        "reasons": [competing_reason or "competing records"],
                    }
                )
                continue
            state, reasons = cell_state(governing, code, unit_id, current_callers)
            if state == "current":
                governing_current.append(governing)
            if code == "A01":
                a01_governing, a01_state = governing, state
            cells.append(
                {
                    "audit": code,
                    "state": state,
                    "review_uuid": governing.get("review_uuid"),
                    "reviewed_commit": governing.get("reviewed_commit"),
                    "reasons": reasons,
                }
            )
        if a01_governing is not None and isinstance(a01_governing.get("unwired_code"), list):
            unwired_units_recorded += 1
            for item in a01_governing["unwired_code"]:
                if isinstance(item, dict):
                    unwired_entries.append(_unwired_entry(unit_id, a01_governing, str(a01_state or "unknown"), item))
        relevant = [c for c in cells if c["state"] != "justified_na"]
        if relevant and all(c["state"] == "current" for c in relevant):
            unit_status = "current"
        elif any(c["state"] == "current" for c in relevant):
            unit_status = "partial"
        elif relevant and all(c["state"] == "never_reviewed" for c in relevant):
            unit_status = "never_reviewed"
        elif any(c["state"] == "stale" for c in relevant):
            unit_status = "stale"
        elif relevant:
            unit_status = "unknown"
        else:
            unit_status = "justified_na"
        last_verified = None
        if governing_current:
            latest = max(
                governing_current,
                key=lambda r: (
                    str(r.get("reviewed_at") or ""),
                    str(r.get("reviewed_commit") or ""),
                    str(r.get("review_uuid") or ""),
                ),
            )
            last_verified = latest.get("reviewed_commit")
        units_payload.append(
            {
                "id": unit_id,
                "title": unit.get("title"),
                "risk": unit.get("risk"),
                "status": unit_status,
                "last_verified_commit": last_verified,
                "cells": cells,
            }
        )

    e_payloads: list[dict[str, object]] = []
    e_paths: list[dict[str, object]] = []
    if unit_ids is None and isinstance(registry.taxonomy, dict):
        e_paths = [item for item in (registry.taxonomy.get("end_to_end_paths") or []) if isinstance(item, dict)]
    for item in sorted(e_paths, key=lambda e: str(e.get("id"))):
        eid = str(item.get("id"))
        e_records = [r for r in records if r.get("end_to_end_path") == eid]
        cells = []
        for code in codes:
            governing, competing_reason = _governing_record(e_records, code)
            if governing is None and competing_reason is None:
                cells.append({"audit": code, "state": "never_reviewed", "review_uuid": None, "reviewed_commit": None, "reasons": []})
            elif governing is None:
                cells.append({"audit": code, "state": "unknown", "review_uuid": None, "reviewed_commit": None, "reasons": [competing_reason or "competing records"]})
            else:
                state, reasons = cell_state(governing, code, None, None)
                cells.append(
                    {
                        "audit": code,
                        "state": state,
                        "review_uuid": governing.get("review_uuid"),
                        "reviewed_commit": governing.get("reviewed_commit"),
                        "reasons": reasons,
                    }
                )
        e_payloads.append({"id": eid, "trace": item.get("trace"), "challenge": item.get("challenge"), "cells": cells})

    findings_by_id: dict[str, dict[str, object]] = {}
    for record in records:
        record_uuid = str(record.get("review_uuid"))
        for item in record.get("findings") or []:
            if not isinstance(item, dict) or not isinstance(item.get("finding_id"), str):
                continue
            fid = item["finding_id"]
            entry = findings_by_id.setdefault(
                fid,
                {
                    "finding_id": fid,
                    "unit": None,
                    "end_to_end_path": None,
                    "audit": item.get("audit"),
                    "summary": item.get("summary"),
                    "status": "open",
                    "resolution_review_uuid": None,
                    "origin_review_uuid": None,
                    "origin_state": "unknown",
                },
            )
            origin_match = FINDING_ID_RE.match(fid)
            if origin_match and origin_match.group(1) == record_uuid and entry["origin_review_uuid"] is None:
                entry["origin_review_uuid"] = record_uuid
                entry["unit"] = record.get("unit")
                entry["end_to_end_path"] = record.get("end_to_end_path")
                entry["audit"] = item.get("audit")
                entry["summary"] = item.get("summary")
            if item.get("status") == "resolved":
                entry["status"] = "resolved"
                entry["resolution_review_uuid"] = item.get("resolution_review_uuid")
    if unit_ids is not None:
        # Status came from all records above; keep the selected units' findings only.
        findings_by_id = {k: v for k, v in findings_by_id.items() if v.get("unit") in selected}
        records = [r for r in records if r.get("unit") in selected]
    for entry in findings_by_id.values():
        origin_uuid = entry.get("origin_review_uuid")
        if not isinstance(origin_uuid, str):
            continue
        origin = next((r for r in records if str(r.get("review_uuid")) == origin_uuid), None)
        if origin is None:
            continue
        origin_unit = origin.get("unit") if isinstance(origin.get("unit"), str) else None
        if origin_unit and origin_unit in registry.units_by_id:
            callers = callers_for(registry_string_list(registry.units_by_id[origin_unit].get("owns")))
        else:
            callers = None
        entry["origin_state"] = freshness_for(origin, origin_unit, callers, entry["audit"])[0]

    cell_counts: dict[str, int] = {}
    for unit in units_payload:
        for cell in unit.get("cells") or []:
            cell_counts[str(cell.get("state"))] = cell_counts.get(str(cell.get("state")), 0) + 1
    return {
        "units": units_payload,
        "end_to_end_paths": e_payloads,
        "findings": [findings_by_id[k] for k in sorted(findings_by_id)],
        "records": [
            {
                "review_uuid": r.get("review_uuid"),
                "path": next((rec.path for rec in loaded.records if rec.data is r), None),
                "unit": r.get("unit"),
                "end_to_end_path": r.get("end_to_end_path"),
                "reviewed_commit": r.get("reviewed_commit"),
                "reviewed_at": r.get("reviewed_at"),
            }
            for r in sorted(records, key=lambda r: str(r.get("review_uuid")))
        ],
        "counts": {
            **{state: cell_counts.get(state, 0) for state in ("current", "stale", "unknown", "never_reviewed", "justified_na")},
            "open_findings": sum(1 for f in findings_by_id.values() if f.get("status") == "open"),
            "resolved_findings": sum(1 for f in findings_by_id.values() if f.get("status") == "resolved"),
            "records": len(records),
        },
        "unwired_code": {
            "units_recorded": unwired_units_recorded,
            "units_total": len(selected),
            "entries": sorted(unwired_entries, key=_unwired_sort_key),
        },
    }
