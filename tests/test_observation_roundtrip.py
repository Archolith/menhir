"""Remote and local ingest must see the same scan: observation -> scan is lossless."""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.infrastructure.project_scanner_core import (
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
    TestEdge as ScannerTestEdge,
)
from menhir.snapshot.observation import (
    MAX_OBSERVATION_BYTES,
    decode_observation,
    encode_observation,
    observation_to_scan,
)
from menhir.snapshot.observation_scan import scan_observation

_SERVER_ASSIGNED = ("project_id", "identity_generation", "scan_generation")


def _normalised(scan: ProjectScanResult) -> dict[str, Any]:
    """Field dict with every list sorted by its repr, since the encoder sorts rows and the
    scanner's own list order is walk order. Equality then means equal multisets of rows."""
    out = dataclasses.asdict(scan)
    for key, value in out.items():
        if isinstance(value, list):
            out[key] = sorted(value, key=repr)
    return out


def _round_trip(scan: ProjectScanResult) -> ProjectScanResult:
    return observation_to_scan(
        decode_observation(encode_observation(scan)), name=scan.name, root_path=scan.root_path
    )


def _assert_parity(scan: ProjectScanResult) -> ProjectScanResult:
    back = _round_trip(scan)
    assert [getattr(back, f) for f in _SERVER_ASSIGNED] == [None, None, None]
    expected = _normalised(scan)
    for field in _SERVER_ASSIGNED:
        expected[field] = None
    assert back.capped_files is None  # not sent, so the server knows only that some may be missing
    expected["capped_files"] = None
    # Not sent, since the server cannot fill in an uploaded project. It is known when no file misses functions.
    expected["folders_without_functions"] = None if scan.truncated_symbol_files else []
    assert _normalised(back) == expected
    return back


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_real_scan_of_rich_fixture_project_is_lossless(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "pkg/shapes.py",
        '"""Shapes module."""\n'
        "from typing import overload\n"
        "from pkg import util\n\n"
        "class Ünï:\n"
        '    """A unicode class."""\n'
        "    @overload\n"
        "    def area(self, a: int) -> int: ...\n"
        "    @overload\n"
        "    def area(self, a: str) -> str: ...\n"
        "    def area(self, a):\n"
        '        """Area of the shape."""\n'
        "        return util.helper(a)\n\n"
        "    @property\n"
        "    def größe(self) -> int:\n"
        "        return 1\n\n"
        "    @classmethod\n"
        "    def make(cls) -> 'Ünï':\n"
        "        return cls()\n\n"
        "    @staticmethod\n"
        "    def tab_doc() -> None:\n"
        '        """Tab\there."""\n',
    )
    _write(tmp_path, "pkg/util.py", "def helper(a):\n    return twice(a)\n\ndef twice(a):\n    return a\n")
    _write(tmp_path, "pkg/broken.py", "import definitely_missing\nfrom . import util\n")
    _write(
        tmp_path,
        "pkg/web.py",
        "from fastapi import FastAPI\napp = FastAPI()\n\n"
        '@app.get("/files/*path")\n'
        "def files(path: str):\n    return path\n\n"
        '@app.post("/users/{id}/名前")\n'
        "def users(id: int):\n    return id\n",
    )
    _write(tmp_path, "requirements.txt", "requests>=2.31,<3\nflask==3.0.0\n")
    _write(tmp_path, "pyproject.toml", '[project]\nname = "demo"\ndependencies = ["httpx[http2]>=0.27"]\n')
    _write(tmp_path, "tests/test_shapes.py", "from pkg import shapes\n\ndef test_area():\n    assert shapes\n")
    _write(tmp_path, "README.md", "# Demo\n\nA demo project with\ttabbed prose.\n")
    many = "".join(f"def fn_{i}():\n    pass\n" for i in range(260))
    _write(tmp_path, "pkg/many.py", many)
    _write(tmp_path, "vendor/inner/.git/HEAD", "ref: refs/heads/main\n")
    _write(tmp_path, "vendor/inner/lib.py", "def inner():\n    pass\n")

    scan = ProjectScanner().scan(tmp_path)

    # The fixture must actually exercise the cases it names.
    area = [s for s in scan.symbols if s.name == "area"]
    assert len(area) >= 3 and len({(s.file_path, s.parent, s.name) for s in area}) == 1
    assert any(s.name == "Ünï" for s in scan.symbols)
    assert {s.decorator for s in scan.symbols} >= {"property", "classmethod", "staticmethod"}
    assert any(s.docstring == "Area of the shape." for s in scan.symbols)
    assert any(e.kind == "http_route" and "*path" in e.name for e in scan.endpoints)
    assert "httpx" in scan.dependencies  # the specifier ">=0.27" and extra are stripped by the scanner
    assert any(f.test_runner for f in scan.files)
    assert scan.truncated_symbol_files
    assert scan.nested_repos
    assert scan.call_edges and scan.imports and scan.directories

    back = _assert_parity(scan)
    # Every overload row survives: no collapse.
    assert len([s for s in back.symbols if s.name == "area"]) == len(area)


def test_hand_built_scan_with_every_field_is_lossless() -> None:
    scan = ProjectScanResult(
        "host",
        "/host/root",
        "python",
        "Described\tproject",
        directories=[DirEntry("pkg", "Package"), DirEntry("pkg/sub", "")],
        files=[
            FileEntry("pkg/a.py", "entrypoint", "Entry", True, 1700000000.123456, ".", "pytest"),
            FileEntry("pkg/sub/b.py", "test", "", False, 0.0, "pkg", ""),
        ],
        dependencies=["requests>=2", "@scope/pkg", "weird name ✓"],
        imports=[ImportEdge("pkg/a.py", "pkg/sub/b.py"), ImportEdge("pkg/a.py", "not/scanned.py")],
        test_edges=[ScannerTestEdge("pkg/sub/b.py", "pkg/a.py"), ScannerTestEdge("ghost_test.py", "pkg/a.py")],
        endpoints=[EndpointEntry("add", "pkg/a.py", "mcp_tool"), EndpointEntry("GET /x?y=1", "pkg/a.py", "http_route")],
        cross_project_refs=[CrossProjectRef("other", "import", "import other in pkg/a.py")],
        scan_fingerprint="f" * 64,
        symbols=[
            SymbolEntry("pkg/a.py", "f", "function", 3, "def f(x: int) -> bool", "Doc.", "", ""),
            SymbolEntry("pkg/a.py", "f", "function", 9, "def f(x: str) -> bool", "", "", ""),
            SymbolEntry("pkg/a.py", "m", "method", 12, "def m(self)", "", "C", "property"),
        ],
        truncated_symbol_files=["pkg/a.py"],
        call_edges=[CallEdge("pkg/a.py::f", "pkg/a.py::C.m"), CallEdge("pkg/a.py::f", "elsewhere::g")],
        name_uses=[NameUse("f", 3, 1), NameUse("m", 1, 0)],
        import_sources_unread=["pkg/a.py"],
        files_discovered=10,
        files_eligible=4,
        files_indexed=2,
        nested_repos=[NestedRepo("vendor/inner", "inner")],
        indexed_commit="b" * 40,
        indexed_repository="https://example.test/org/repo",
        indexed_dirty=True,
        omitted_files=6,
        function_folders=[],
        filled_folders=[],
        project_id="server",
        identity_generation=1,
        scan_generation=2,
    )
    back = _assert_parity(scan)
    assert back.name == "host" and back.root_path == "/host/root"
    # Dangling edges and unknown endpoints are carried, not filtered.
    assert len(back.imports) == len(back.test_edges) == len(back.call_edges) == 2


@pytest.mark.skipif(not os.environ.get("MENHIR_OBSERVATION_SELF_SCAN"), reason="~30 s; set MENHIR_OBSERVATION_SELF_SCAN=1")
def test_menhir_repository_scan_parity() -> None:
    scan = scan_observation(Path(__file__).resolve().parents[1])
    assert len(encode_observation(scan)) < MAX_OBSERVATION_BYTES
    _assert_parity(scan)


def test_real_menhir_style_package_scan_parity(tmp_path: Path) -> None:
    """A second real scan through the offline scanner entry point, as the standalone wheel runs it."""
    _write(tmp_path, "m.py", "def a():\n    return b()\n\ndef b():\n    return 1\n")
    scan = scan_observation(tmp_path)
    _assert_parity(scan)
