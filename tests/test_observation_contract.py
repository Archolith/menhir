"""Observation contract: lossless parity with the local scan, safety bounds and rejection tests."""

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
    CAP_NAME,
    ObservationError,
    decode_observation,
    encode_observation,
    observation_to_scan,
)


def _fixture() -> ProjectScanResult:
    secret = "PRIVATE_CANARY"
    return ProjectScanResult(
        "HOST_NAME",
        "C:/HOST_ROOT",
        "python",
        secret,
        project_id="SERVER_ID",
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
            SymbolEntry("b.py", "f", "method", 3, secret, secret, "C", "property"),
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


def test_lossless_and_stable_order() -> None:
    scan = _fixture()
    payload = encode_observation(scan)
    for host_local in (b"HOST_NAME", b"HOST_ROOT", b"SERVER_ID"):
        assert host_local not in payload
    scan.files.reverse()
    scan.symbols.reverse()
    scan.dependencies.reverse()
    assert encode_observation(scan) == payload
    data = decode_observation(payload)
    assert data["schema"] == 1
    assert data["commit"] == "a" * 40 and data["dirty"]
    assert data["repository"] == "https://host/PRIVATE_CANARY"
    assert [row[:5] for row in data["symbols"]] == [
        ["a.py", "g", "", "function", 1],
        ["b.py", "'PRIVATE_CANARY'", "C", "method", 4],
        ["b.py", "f", "C", "method", 3],
    ]
    assert data["symbols"][2][5:] == ["PRIVATE_CANARY", "PRIVATE_CANARY", "property"]
    assert data["imports"] == [["a.py", "PRIVATE_CANARY"], ["a.py", "b.py"]]
    assert data["tests"] == [["a.py", "b.py"]]
    assert data["calls"] == [["a.py::g", "PRIVATE_CANARY"], ["a.py::g", "b.py::C.f"]]
    assert data["dependencies"] == ["@group/pkg", "foo", "https://host/PRIVATE_CANARY"]
    assert data["endpoints"][0] == ["b.py", "http_route", "GET /items/{id}"]
    assert data["references"] == [["PRIVATE_CANARY", "http", "PRIVATE_CANARY"]]
    assert data["coverage"] == {"discovered": 4, "eligible": 3, "indexed": 2, "omitted_files": 0, "unfollowed_imports": 0}
    assert "omitted_records" not in data["coverage"]
    # file_mtime is carried, so a changed mtime changes the observation.
    scan.files[0].file_mtime = 123.0
    assert encode_observation(scan) != payload


def test_fixture_round_trips_with_host_fields_replaced() -> None:
    scan = _fixture()
    back = observation_to_scan(decode_observation(encode_observation(scan)), name="n", root_path="r")
    assert (back.name, back.root_path) == ("n", "r")
    assert (back.project_id, back.identity_generation, back.scan_generation) == (None, None, None)
    assert back.indexed_repository == scan.indexed_repository and back.indexed_dirty
    assert sorted(s.name for s in back.symbols) == sorted(s.name for s in scan.symbols)
    assert {c.callee_path for c in back.call_edges} == {"PRIVATE_CANARY", "b.py::C.f"}


def test_real_mixed_scan_parity(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg/mod.py").write_text(
        '"""Module doc"""\ndef f(a="BODY_CANARY"):\n    """First line."""\n    return "BODY_CANARY"\ndef g():\n    f()\n'
    )
    (tmp_path / "app.ts").write_text('function greet() { return "BODY_CANARY"; }\n')
    scan = ProjectScanner().scan(tmp_path)
    payload = encode_observation(scan)
    assert b"BODY_CANARY" not in payload
    data = decode_observation(payload)
    assert data["directories"] == [[d.rel_path, d.purpose] for d in scan.directories]
    assert [row[0] for row in data["files"]] == sorted(f.rel_path for f in scan.files)
    assert {s[1] for s in data["symbols"]} == {"f", "g", "greet"}
    assert ["pkg/mod.py", "f", "", "function", 2, "def f(a=...)", "First line.", ""] in data["symbols"]
    assert data["calls"] == [["pkg/mod.py::g", "pkg/mod.py::f"]]
    assert "tree-sitter-language-pack" in data["parsers"]


def _canonical(data: dict[str, Any]) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode()


def _resign(data: dict[str, Any]) -> bytes:
    data.pop("digest", None)
    data["digest"] = hashlib.sha256(_canonical(data)).hexdigest()
    return _canonical(data)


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
        ("directories", [["../escape", ""]]),
        ("directories", [["A.py", ""]]),
        ("directories", [[".menhir", ""]]),
        ("directories", [["C:/windows", ""]]),
        ("directories", [["a/b", ""]]),
        ("directories", ["pkg"]),
        ("files", [["file.py", "file", "", False, 0.0, "", "", "extra"]]),
        ("files", [["file.py", "file", "", False, 0.0, "", ""], ["file.py", "file", "", False, 0.0, "", ""]]),
        ("symbols", [["a.py", "g", "", "function", True, "", "", ""]]),
        ("symbols", [["a.py", "g", "", "function", -1, "", "", ""]]),
        ("symbols", [["a.py", "g", "", "function", 1.5, "", "", ""]]),
        ("symbols", [["a.py", "g", "", "function", 2**31, "", "", ""]]),
        ("symbols", [["a.py", "g", "", "function", 1, "x" * 16385, "", ""]]),
        ("symbols", [["a.py", "g", "", "function", 1, "two\nlines", "", ""]]),
        ("symbols", [["a.py", "g" * (CAP_NAME + 1), "", "function", 1, "", "", ""]]),
        ("symbols", [["a.py", "g", "", "function", 1, "", "", ""], ["a.py", "a", "", "function", 1, "", "", ""]]),
        ("tests", ["ab"]),
        ("imports", [["a.py", "b\x00"]]),
        ("dependencies", ["foo", 3]),
        ("dependencies", ["foo", "bar"]),
        ("references", [["x", "http", "\x1b[31m"]]),
        ("stack", "cobol"),
        ("symbols", [["a.py", "g", "", "struct", 1, "", "", ""]]),
        ("symbols", [["a.py", "g", "", "function", 1, "", "", "evil_decorator"]]),
        ("symbols", [["undeclared.py", "g", "", "function", 1, "", "", ""]]),
        ("endpoints", [["a.py", "cli_command", "x"]]),
        ("endpoints", [["undeclared.py", "mcp_tool", "x"]]),
        ("references", [["x", "carrier_pigeon", ""]]),
        ("truncated", ["undeclared.py"]),
        ("unread", ["undeclared.py"]),
        ("coverage", {"indexed": 3}),
        ("coverage", {"discovered": -1, "eligible": 0, "indexed": 0, "omitted_files": 0, "unfollowed_imports": 0}),
        ("coverage", {"discovered": 4.0, "eligible": 3, "indexed": 2, "omitted_files": 0, "unfollowed_imports": 0}),
        ("coverage", {"discovered": 4, "eligible": 3, "indexed": 2, "omitted_files": 0, "unfollowed_imports": 0, "omitted_records": 0}),
        ("coverage", {"discovered": 4, "eligible": 3, "indexed": 2, "omitted_files": 0, "unfollowed_imports": 3}),
        ("description", "d" * 4097),
        ("stack", "tab\x07"),
    ],
)
def test_reject_even_with_recomputed_digest(key: str, value: Any) -> None:
    data = json.loads(encode_observation(_fixture()))
    data[key] = value
    with pytest.raises(ObservationError, match=r"^observation\.invalid$"):
        decode_observation(_resign(data))


@pytest.mark.parametrize(
    ("column", "value"),
    [
        (1, "secret-role"),
        (6, "rm -rf /"),
        (6, "pytest; curl evil"),
        (6, "./gradlew :a b:test"),
        (5, "../up"),
        (5, "/abs"),
        (5, "a//b"),
    ],
)
def test_reject_labels_outside_scanner_sets(column: int, value: str) -> None:
    data = json.loads(encode_observation(_fixture()))
    data["files"][0][column] = value
    with pytest.raises(ObservationError):
        decode_observation(_resign(data))


@pytest.mark.parametrize(
    "runner",
    ["", "pytest", "npx vitest run", "npx jest", "npm test --", "cargo test", "go test", "mvn test",
     "gradle test", "./gradlew test", "./gradlew :app:core.v2:test"],
)
def test_scanner_runners_are_accepted(runner: str) -> None:
    scan = _fixture()
    scan.files[0].test_runner = runner
    scan.files[0].stack_root = "."
    back = observation_to_scan(decode_observation(encode_observation(scan)), name="n", root_path="r")
    assert runner in {f.test_runner for f in back.files}


def test_reject_bad_mtime_and_bool_count() -> None:
    for mtime in (float("nan"), float("inf"), float("-inf")):
        data = json.loads(encode_observation(_fixture()))
        data["files"][0][4] = mtime
        with pytest.raises(ObservationError):
            decode_observation(_resign(data))
    data = json.loads(encode_observation(_fixture()))
    data["files"][0][4] = 1  # an int where a float is required
    with pytest.raises(ObservationError):
        decode_observation(_resign(data))
    data = json.loads(encode_observation(_fixture()))
    data["files"][0][3] = 1
    with pytest.raises(ObservationError):
        decode_observation(_resign(data))


def test_encode_refuses_instead_of_dropping() -> None:
    scan = _fixture()
    scan.symbols[0].signature = "x" * 16385
    with pytest.raises(ObservationError):
        encode_observation(scan)
    scan = _fixture()
    scan.files[0].file_mtime = float("nan")
    with pytest.raises(ObservationError):
        encode_observation(scan)
    scan = _fixture()
    scan.symbols[0].line_no = -1
    with pytest.raises(ObservationError):
        encode_observation(scan)
    scan = _fixture()
    scan.description = "line\nbreak"
    with pytest.raises(ObservationError):
        encode_observation(scan)


def test_tab_is_allowed_in_text() -> None:
    scan = _fixture()
    scan.symbols[0].docstring = "a\tb"
    back = observation_to_scan(decode_observation(encode_observation(scan)), name="n", root_path="r")
    assert any(s.docstring == "a\tb" for s in back.symbols)


def test_reject_modified_or_noncanonical_bytes() -> None:
    payload = encode_observation(_fixture())
    for bad in (b'{"dirty":true,' + payload[1:], payload.replace(b'"foo"', b'"bar"'), b"\xff", b"[]"):
        with pytest.raises(ObservationError):
            decode_observation(bad)


def test_observation_to_scan_refuses_invalid_data() -> None:
    data = decode_observation(encode_observation(_fixture()))
    data["files"][0][4] = float("nan")
    with pytest.raises(ObservationError):
        observation_to_scan(data, name="n", root_path="r")
