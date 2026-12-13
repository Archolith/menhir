"""Metadata contract parity, privacy and rejection tests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.infrastructure.project_scanner_core import (
    CallEdge,
    CrossProjectRef,
    EndpointEntry,
    FileEntry,
    ImportEdge,
    ProjectScanResult,
    SymbolEntry,
    TestEdge as ScannerTestEdge,
)
from menhir.snapshot.observation import (
    ObservationError,
    decode_observation,
    encode_observation,
)


def _fixture() -> ProjectScanResult:
    secret = "PRIVATE_CANARY"
    return ProjectScanResult(
        secret,
        "C:/" + secret,
        "python",
        secret,
        project_id=secret,
        identity_generation=2,
        scan_generation=3,
        indexed_repository="https://host/" + secret,
        indexed_dirty=True,
        indexed_commit="a" * 40,
        files=[FileEntry("b.py", description=secret), FileEntry("a.py", "test")],
        files_discovered=4,
        files_eligible=3,
        files_indexed=2,
        symbols=[
            SymbolEntry("b.py", "f", "method", 3, secret, secret, "C", secret),
            SymbolEntry("a.py", "g", "function", 1, secret, secret, ""),
            SymbolEntry("b.py", "'PRIVATE_CANARY'", "method", 4, "", "", "C"),
        ],
        imports=[ImportEdge("a.py", "b.py"), ImportEdge("a.py", secret)],
        call_edges=[CallEdge("a.py::g", "b.py::C.f"), CallEdge("a.py::g", secret)],
        test_edges=[ScannerTestEdge("a.py", "b.py")],
        dependencies=["@group/pkg", "foo", "https://host/" + secret],
        endpoints=[
            EndpointEntry("GET /items/{id}", "b.py", "http_route"),
            EndpointEntry("POST /private?token=" + secret, "b.py", "http_route"),
        ],
        cross_project_refs=[CrossProjectRef(secret, "http", secret)],
    )


def test_metadata_only_and_stable_order() -> None:
    scan = _fixture()
    payload = encode_observation(scan)
    assert b"PRIVATE_CANARY" not in payload
    scan.files.reverse()
    scan.symbols.reverse()
    scan.dependencies.reverse()
    scan.files[0].file_mtime = 123.0
    assert encode_observation(scan) == payload
    data = decode_observation(payload)
    assert data["schema"] == 1
    assert data["commit"] == "a" * 40 and data["dirty"]
    assert data["symbols"] == [["a.py", "g", "", "function", 1], ["b.py", "f", "C", "method", 3]]
    assert data["imports"] == data["tests"] == [["a.py", "b.py"]]
    assert data["calls"] == [["a.py::g", "b.py::C.f"]]
    assert data["dependencies"] == ["@group/pkg", "foo"]
    assert data["endpoints"] == [["b.py", "http_route", "GET /items/{id}"]]
    assert data["coverage"]["omitted_records"] == 6
    assert data["coverage"]["indexed"] < data["coverage"]["eligible"]


def test_real_mixed_scan_parity(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/mod.py").write_text(
        '"""PRIVATE_CANARY"""\ndef f(a="PRIVATE_CANARY"):\n    pass\ndef g():\n    f()\n'
    )
    (tmp_path / "app.ts").write_text('function greet() {return "PRIVATE_CANARY";}\n')
    scan = ProjectScanner().scan(tmp_path)
    payload = encode_observation(scan)
    assert b"PRIVATE_CANARY" not in payload
    data = decode_observation(payload)
    assert data["directories"] == ["pkg"]
    assert data["files"] == sorted([f.rel_path, f.role, f.symbols_truncated] for f in scan.files)
    assert {s[1] for s in data["symbols"]} == {"f", "g", "greet"}
    assert data["calls"] == [["pkg/mod.py::g", "pkg/mod.py::f"]]
    assert "tree-sitter-language-pack" in data["parsers"]


def _canonical(data: dict[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("schema", True),
        ("scanner", 0),
        ("policy", 999),
        ("dirty", 0),
        ("project_id", "injected"),
        ("commit", "not a hash"),
        ("parsers", {"unknown": "2.0"}),
        ("directories", ["../escape"]),
        ("directories", ["A.py"]),
        ("directories", [".menhir"]),
        ("directories", [".env"]),
        ("directories", ["C:/windows"]),
        ("directories", ["a/b"]),
        ("files", [["file.py", "file", False, "description"]]),
        ("symbols", [["a.py", "g", "", "function", True]]),
        ("symbols", [["a.py", "g", "", "function", 1], ["a.py", "g", "", "function", 2]]),
        ("imports", [["a.py", "missing"]]),
        ("tests", ["ab"]),
        ("calls", [["a.py::g", "fake"]]),
        ("dependencies", ["foo", "foo"]),
        ("dependencies", ["https://secret"]),
        ("endpoints", [["b.py", "http_route", "GET /?token=secret"]]),
        ("coverage", {"indexed": 3}),
    ],
)
def test_reject_even_with_recomputed_digest(key: str, value: Any) -> None:
    data = json.loads(encode_observation(_fixture()))
    del data["digest"]
    data[key] = value
    data["digest"] = hashlib.sha256(_canonical(data)).hexdigest()
    with pytest.raises(ObservationError, match=r"^observation\.invalid$"):
        decode_observation(_canonical(data))


def test_reject_modified_or_noncanonical_bytes() -> None:
    payload = encode_observation(_fixture())
    for bad in (b'{"dirty":true,' + payload[1:], payload.replace(b'"foo"', b'"bar"'), b"\xff", b"[]"):
        with pytest.raises(ObservationError):
            decode_observation(bad)
