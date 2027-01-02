"""Operator-selected, read-only additions to file blast radius."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from itertools import islice
from pathlib import Path
from threading import Lock
from typing import Protocol

from menhir.infrastructure.paths import state_dir

_LOG = logging.getLogger(__name__)
_MAX_LINKS = 25
_MAX_PROVIDERS = 8


@dataclass(frozen=True)
class ImpactRequest:
    project: str
    paths: tuple[str, ...]
    revision: str
    clean_index: bool
    mentioned_tests: frozenset[str] = frozenset()
    audit_cursor: str = ""


@dataclass(frozen=True)
class ImpactReport:
    status: str
    details: tuple[str, ...] = ()
    coverage: str = ""


class ImpactProvider(Protocol):
    """Trusted implementations describe their scope and report independently."""

    capabilities: str

    def inspect(self, request: ImpactRequest) -> ImpactReport: ...


def _read_bytes(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError("Expected a regular file")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Impact data exceeds size limit")
    return raw


def _decode(raw: bytes) -> dict:
    data = json.loads(raw.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("Expected an object")
    return data


# Cache only the decoded document. Callers treat it as read-only and still
# check the indexed revision and coverage for each request. Exact bytes also
# detect in-place rewrites with unchanged size and mtime.
_cached_decode = lru_cache(maxsize=2)(_decode)
_decode_lock = Lock()


def _snapshot(path: Path) -> tuple[dict, str]:
    raw = _read_bytes(path, 16 * 1024 * 1024)
    digest = hashlib.sha256(raw).hexdigest()
    if len(raw) > 1024 * 1024:
        return _decode(raw), digest
    # lru_cache alone permits duplicate concurrent misses. Keep disk I/O and
    # oversized decodes outside this critical section.
    with _decode_lock:
        return _cached_decode(raw), digest


def _link(unit: str, roles: list[str]) -> str:
    if not re.fullmatch(r"S[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", unit):
        raise ValueError("Invalid unit")
    if not isinstance(roles, list) or not 1 <= len(roles) <= 4:
        raise ValueError("Invalid roles")
    if not set(roles) <= {"owns", "tests", "watches", "evidence"}:
        raise ValueError("Unknown role")
    return f"{unit} ({', '.join(roles)})"


def _positions(values: list[int]) -> set[int]:
    if not isinstance(values, list) or len(values) > 5000:
        raise ValueError("Invalid history")
    if any(type(v) is not int or not 0 <= v < 5000 for v in values):
        raise ValueError("Invalid commit position")
    return set(values)


def _terms(path: str) -> set[str]:
    return set(Path(path).stem.lower().split("_")) - {"test", "tests", "py", "online", "the", "a"}


def _suggestions(request: ImpactRequest, files: dict, history: dict) -> tuple[str, ...]:
    """Rank owner-declared tests by recency-weighted co-changes, then filename similarity."""
    owners = {
        unit for path in request.paths for unit, roles in files[path].items() if "owns" in roles
    }
    touched = set().union(*(_positions(history.get(path, [])) for path in request.paths))
    weights = {pos: 10 / (10 + rank) for rank, pos in enumerate(sorted(touched)[:80])}
    terms = [_terms(path) for path in request.paths]
    ranked = []
    for path, positions in history.items():
        if not re.fullmatch(r"tests/(?:[\w.-]+/)*test_[\w.-]+\.py", path, re.ASCII):
            continue
        if path in request.mentioned_tests or path in request.paths or ".." in path.split("/"):
            continue
        units = sorted(u for u in owners if "tests" in files[path].get(u, ()))
        if not units:
            continue
        common = sorted(_positions(positions) & weights.keys())
        if common:
            tokens = _terms(path)
            overlap = max(len(tokens & t) / max(1, len(tokens | t)) for t in terms)
            score = sum(weights[p] for p in common)
            ranked.append((-score, -overlap, path, units[0], len(common)))
    return tuple(
        f"Review suggestion: {path} (unit {unit}, shared commits: {count})"
        for _, _, path, unit, count in sorted(ranked)[:3]
    )


class AuditProvider:
    capabilities = "declared ownership, watches, tests and citations (review freshness unchecked)"

    def __init__(self, directory: Path, options: dict) -> None:
        self.suggest_tests = options.get("suggest_tests") is True
        name = options["snapshot"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+\.json", name):
            raise ValueError("Expected a snapshot basename")
        self.snapshot = directory / name

    def inspect(self, request: ImpactRequest) -> ImpactReport:
        if not request.clean_index or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", request.revision):
            return ImpactReport("unverified index")
        data, digest = _snapshot(self.snapshot)
        if data["schema"] != 1 or not isinstance(data["files"], dict):
            raise ValueError("Unknown audit format")
        if data["revision"] != request.revision:
            return ImpactReport("stale snapshot")
        report = self._matches(request, data["files"], digest)
        if not self.suggest_tests or report.status != "complete":
            return report
        try:
            extra = _suggestions(request, data["files"], data["test_history"])
        except (AttributeError, KeyError, TypeError, ValueError):
            extra = ("Review suggestions unavailable. Check the test history export.",)
        return ImpactReport(report.status, report.details + extra, report.coverage)

    @staticmethod
    def _matches(request: ImpactRequest, files: dict, digest: str) -> ImpactReport:
        present = [path for path in request.paths if path in files]
        missing = len(request.paths) - len(present)
        total = sum(len(files[path]) for path in present)
        start = _offset(request, digest, total)
        if start is None:
            return ImpactReport("invalid or stale audit_cursor (restart without cursor)")
        stop = min(start + _MAX_LINKS, total)
        rows = tuple(islice(_links(present, files), start, stop))
        coverage = f"displayed {len(rows)}/{total} links, paths present {len(present)}/{len(request.paths)}"
        if stop < total:
            coverage += f"\n  audit_cursor={_cursor(request, digest, stop)}"
        if missing:
            status = f"partial ({missing} paths absent)"
        elif total > _MAX_LINKS:
            status = "partial (link limit)"
        else:
            status = "complete" if rows else "complete (no declared links)"
        return ImpactReport(status, rows, coverage)


def _links(paths: list[str], files: dict) -> Iterator[str]:
    for path in paths:
        for unit, roles in sorted(files[path].items()):
            yield f"{ascii(path)[:200]}: {_link(unit, roles)}"


def _cursor(request: ImpactRequest, digest: str, offset: int) -> str:
    scope = [request.project, request.paths, request.revision, digest, offset]
    return f"{offset}." + hashlib.sha256(json.dumps(scope).encode()).hexdigest()


def _offset(request: ImpactRequest, digest: str, total: int) -> int | None:
    token = request.audit_cursor
    if not token:
        return 0
    if not re.fullmatch(r"[1-9][0-9]{0,7}\.[0-9a-f]{64}", token):
        return None
    offset = int(token.partition(".")[0])
    if offset >= total or offset % _MAX_LINKS or token != _cursor(request, digest, offset):
        return None
    return offset


# Registration is host code. Configuration cannot supply an import path.
PROVIDERS: Mapping[str, Callable[[Path, dict], ImpactProvider]] = {"menhir_audit": AuditProvider}


@lru_cache(maxsize=8)
def _configuration(directory: Path) -> dict:
    try:
        projects = _decode(_read_bytes(directory / "impact-providers.json", 65536))["projects"]
        if isinstance(projects, dict):
            return projects
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, RecursionError):
        pass
    _LOG.warning("Invalid impact provider configuration. Optional impact disabled.")
    return {}


def _render(directory: Path, options: dict, request: ImpactRequest) -> str:
    name = options["type"]
    provider = PROVIDERS[name](directory, options)
    result = provider.inspect(request)
    revision = request.revision[:12] if re.fullmatch(r"[0-9a-f]{12}", request.revision[:12]) else "unknown"
    heading = f"\n{name} [{provider.capabilities}] at index {revision}: {result.status}"
    if result.coverage:
        heading += f" - {result.coverage}"
    return heading + "".join(f"\n  {line}" for line in result.details)


async def _section(directory: Path, options: dict, request: ImpactRequest) -> str:
    try:
        return await asyncio.wait_for(asyncio.to_thread(_render, directory, options, request), timeout=2)
    except Exception:
        # Never expose local filenames, exception text or arbitrary configuration strings.
        name = options.get("type")
        label = name if isinstance(name, str) and name in PROVIDERS else "Unknown impact provider"
        return f"\n{label}: unavailable (no conclusion)"


async def optional_impact(
    project: str, paths: list[str], meta: dict, *, answer: str = "", audit_cursor: str = "",
) -> str:
    """Append independent evidence only for explicitly enabled projects."""
    try:
        directory = state_dir()
        projects = await asyncio.wait_for(asyncio.to_thread(_configuration, directory), timeout=2)
    except Exception:
        _LOG.warning("Cannot load impact provider configuration.")
        return ""
    entries = projects.get(project)
    if not isinstance(entries, list):
        return ""
    enabled = [item for item in entries if isinstance(item, dict) and item.get("enabled") is True]
    if not enabled or not paths:
        return ""
    clean = (
        meta.get("indexed_dirty") is False
        and meta.get("files_indexed") is not None
        and not meta.get("partial_index")
        and not meta.get("folders_pending")
    )
    mentioned = frozenset(re.findall(r"\btests/[\w./-]+\.py", answer))
    request = ImpactRequest(
        project, tuple(dict.fromkeys(paths)), str(meta.get("indexed_commit") or ""), clean, mentioned, audit_cursor,
    )
    sections = await asyncio.gather(*(_section(directory, item, request) for item in enabled[:_MAX_PROVIDERS]))
    suffix = "\nPartial impact (provider limit)" if len(enabled) > _MAX_PROVIDERS else ""
    return "".join(sections) + suffix
