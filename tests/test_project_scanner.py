"""Tests for infrastructure.project_scanner — deterministic project scanning."""

from __future__ import annotations

import os
import subprocess
import textwrap
import time
from pathlib import Path

import pytest

from menhir.infrastructure.project_scanner import (
    ProjectScanner,
    SCANNER_SCHEMA_VERSION,
    _MAX_KEY_FILES,
    _cap_files,
    _classify_file_role,
    _detect_endpoints,
    _detect_test_edges,
    _first_paragraph,
    _parse_imports,
    is_eligible_file,
    FileEntry,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write(root: Path, rel: str, content: str = "") -> None:
    """Create a file inside a temp directory."""
    p = root / rel.replace("/", os.sep)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)


def _make_python_project(tmp_path: Path) -> Path:
    """Scaffold a minimal Python project tree."""
    root = tmp_path / "myproject"
    root.mkdir()
    _write(root, "pyproject.toml", textwrap.dedent("""\
        [project]
        name = "myproject"
        dependencies = [
          "requests>=2.0",
          "pydantic>=2.0,<3",
        ]
    """))
    _write(root, ".gitignore", "*.pyc\n__pycache__/\nbuild/\n")
    _write(root, ".agent/README.md", "# My Project\n\nA demo project for testing.\n")
    _write(root, "src/myproject/__init__.py", "")
    _write(root, "src/myproject/__main__.py", 'if __name__ == "__main__": pass')
    _write(root, "src/myproject/services/ingest.py", textwrap.dedent("""\
        from myproject.infrastructure.db import connect
        from myproject.domain.models import Foo

        def ingest(): pass
    """))
    _write(root, "src/myproject/infrastructure/db.py", "def connect(): pass")
    _write(root, "src/myproject/domain/models.py", "class Foo: pass")
    _write(root, "src/myproject/app.py", textwrap.dedent("""\
        from fastapi import FastAPI
        app = FastAPI()

        @app.get("/health")
        def health(): return {"ok": True}

        @app.post("/ingest")
        def do_ingest(): pass
    """))
    _write(root, "tests/__init__.py", "")
    _write(root, "tests/test_ingest.py", textwrap.dedent("""\
        from myproject.services.ingest import ingest
        def test_ingest(): pass
    """))
    _write(root, "tests/test_db.py", "def test_db(): pass")
    # A file that should be skipped by .gitignore
    _write(root, "build/out.txt", "should be skipped")
    return root


# ---------------------------------------------------------------------------
# File role classification
# ---------------------------------------------------------------------------

class TestClassifyFileRole:
    def test_entrypoint_main(self):
        assert _classify_file_role("src/myapp/__main__.py") == "entrypoint"

    def test_entrypoint_app(self):
        assert _classify_file_role("app.py") == "entrypoint"

    def test_entrypoint_bot(self):
        assert _classify_file_role("bot/bot.py") == "entrypoint"

    def test_config_toml(self):
        assert _classify_file_role("pyproject.toml") == "config"

    def test_config_env(self):
        assert _classify_file_role(".env") == "config"

    def test_config_env_example(self):
        assert _classify_file_role(".env.example") == "config"

    def test_config_claude_md(self):
        assert _classify_file_role("CLAUDE.md") == "config"

    def test_config_dockerfile(self):
        assert _classify_file_role("Dockerfile") == "config"

    def test_test_in_tests_dir(self):
        assert _classify_file_role("tests/test_foo.py") == "test"

    def test_test_prefix(self):
        assert _classify_file_role("test_bar.py") == "test"

    def test_test_suffix(self):
        assert _classify_file_role("bar_test.py") == "test"

    def test_test_ts_spec(self):
        assert _classify_file_role("components/Foo.spec.tsx") == "test"

    def test_regular_file(self):
        assert _classify_file_role("src/myapp/services/foo.py") == "file"

    def test_nested_config_not_config(self):
        # JSON in a nested dir is just a file, not config
        assert _classify_file_role("src/data/schema.json") == "file"


# ---------------------------------------------------------------------------
# Scanner integration
# ---------------------------------------------------------------------------

class TestProjectScanner:
    def test_scan_basic(self, tmp_path):
        root = _make_python_project(tmp_path)
        scanner = ProjectScanner()
        result = scanner.scan(root)

        assert result.name == "myproject"
        assert result.stack == "python"
        assert "demo project" in result.description.lower()

    def test_scan_directories(self, tmp_path):
        root = _make_python_project(tmp_path)
        result = ProjectScanner().scan(root)
        dir_paths = {d.rel_path for d in result.directories}
        assert "src" in dir_paths
        assert "tests" in dir_paths
        assert "src/myproject" in dir_paths

    def test_scan_skips_gitignore(self, tmp_path):
        root = _make_python_project(tmp_path)
        result = ProjectScanner().scan(root)
        all_paths = {f.rel_path for f in result.files}
        assert "build/out.txt" not in all_paths

    def test_scan_roles(self, tmp_path):
        root = _make_python_project(tmp_path)
        result = ProjectScanner().scan(root)
        roles = {f.rel_path: f.role for f in result.files}
        assert roles.get("src/myproject/__main__.py") == "entrypoint"
        assert roles.get("pyproject.toml") == "config"
        assert roles.get("tests/test_ingest.py") == "test"
        assert roles.get("src/myproject/services/ingest.py") == "file"

    def test_scan_dependencies(self, tmp_path):
        root = _make_python_project(tmp_path)
        result = ProjectScanner().scan(root)
        assert "requests" in result.dependencies
        assert "pydantic" in result.dependencies

    def test_scan_fingerprint_stable(self, tmp_path):
        root = _make_python_project(tmp_path)
        scanner = ProjectScanner()
        r1 = scanner.scan(root)
        r2 = scanner.scan(root)
        assert r1.scan_fingerprint == r2.scan_fingerprint

    def test_scan_fingerprint_changes(self, tmp_path):
        root = _make_python_project(tmp_path)
        scanner = ProjectScanner()
        r1 = scanner.scan(root)
        _write(root, "src/myproject/new_file.py", "x = 1")
        r2 = scanner.scan(root)
        assert r1.scan_fingerprint != r2.scan_fingerprint

    def test_unreadable_source_file_changes_scan_fingerprint(self, tmp_path, monkeypatch):
        """An unread file changes the fingerprint so the scan that can read it again is not skipped."""
        from menhir.infrastructure import project_scanner

        _write(tmp_path, "src/app.ts", "export function hello(): number { return 1 }\n")
        target = tmp_path / "src" / "app.ts"
        real_read = project_scanner._read_text_for_scan

        def unreadable(path):
            if Path(path) == target:
                raise OSError("unreadable")
            return real_read(path)

        with monkeypatch.context() as patch:
            patch.setattr(project_scanner, "_read_text_for_scan", unreadable)
            unread = ProjectScanner().scan(tmp_path)
            again = ProjectScanner().scan(tmp_path)
        readable = ProjectScanner().scan(tmp_path)

        assert unread.scan_fingerprint == again.scan_fingerprint
        assert unread.scan_fingerprint != readable.scan_fingerprint
        assert "src/app.ts" in {s.file_path for s in readable.symbols}
        assert readable.scan_fingerprint == ProjectScanner().scan(tmp_path).scan_fingerprint

    def test_beacon_generated_and_scratch_files_do_not_change_scan(self, tmp_path):
        root = _make_python_project(tmp_path)
        scanner = ProjectScanner()
        baseline = scanner.scan(root)

        excluded = {
            "beacon.generated.yaml",
            ".beacon.generated.lock",
            ".beacon.generated.abc123.tmp",
            ".beacon-evidence-abc123.json",
        }
        for name in excluded:
            _write(root, name, f"scratch for {name}")

        after = scanner.scan(root)
        assert after.scan_fingerprint == baseline.scan_fingerprint
        assert {entry.rel_path for entry in after.files}.isdisjoint(excluded)

    def test_scan_name_override(self, tmp_path):
        root = _make_python_project(tmp_path)
        result = ProjectScanner().scan(root, name="custom-name")
        assert result.name == "custom-name"

    def test_scan_invalid_dir(self, tmp_path):
        with pytest.raises(ValueError, match="Not a directory"):
            ProjectScanner().scan(tmp_path / "nonexistent")

    def test_walk_error_refuses_incomplete_scan(self, tmp_path, monkeypatch):
        root = _make_python_project(tmp_path)
        real_walk = os.walk

        def unreadable_walk(path, **kwargs):
            if Path(path) != root:
                yield from real_walk(path, **kwargs)
                return
            yield str(path), ["src"], ["pyproject.toml"]
            kwargs["onerror"](PermissionError(13, "Access denied", str(path / "src")))

        monkeypatch.setattr("menhir.infrastructure.project_scanner.os.walk", unreadable_walk)
        with pytest.raises(OSError, match="could not traverse"):
            ProjectScanner().scan(root)

    def test_stat_error_refuses_incomplete_scan(self, tmp_path, monkeypatch):
        root = _make_python_project(tmp_path)
        real_getmtime = os.path.getmtime

        def unreadable_stat(path):
            if str(path).endswith("pyproject.toml"):
                raise PermissionError(13, "Access denied", str(path))
            return real_getmtime(path)

        monkeypatch.setattr("menhir.infrastructure.project_scanner.os.path.getmtime", unreadable_stat)
        with pytest.raises(OSError, match="could not stat"):
            ProjectScanner().scan(root)

    def test_read_error_refuses_incomplete_scan(self, tmp_path, monkeypatch):
        root = _make_python_project(tmp_path)
        from menhir.infrastructure import project_scanner
        from menhir.infrastructure import project_scanner_core

        real_read = project_scanner_core.read_text_utf8

        def unreadable_source(path):
            if str(path).endswith("ingest.py"):
                raise PermissionError(13, "Access denied", str(path))
            return real_read(path)

        monkeypatch.setattr(project_scanner_core, "read_text_utf8", unreadable_source)
        with pytest.raises(project_scanner.ScanReadError, match="could not read"):
            ProjectScanner().scan(root)


# ---------------------------------------------------------------------------
# Import parsing
# ---------------------------------------------------------------------------

class TestPythonDependencies:
    def _deps(self, tmp_path: Path, pyproject: str) -> list[str]:
        _write(tmp_path, "pyproject.toml", pyproject)
        return ProjectScanner().scan(tmp_path).dependencies

    def test_extras_do_not_end_a_multi_line_list(self, tmp_path):
        deps = self._deps(tmp_path, textwrap.dedent("""\
            [project]
            name = "shop-api"
            dependencies = [
              "fastapi>=0.110",
              "uvicorn[standard]>=0.29",
              'psycopg[binary,pool]~=3.1',
              # "celery[redis]",
              "ruamel.yaml>=0.18",
              "tomli>=2.0; python_version < '3.11'",
              "internal-auth @ git+https://example.com/auth.git",
            ]

            [project.optional-dependencies]
            dev = ["pytest"]
        """))
        assert deps == ["fastapi", "uvicorn", "psycopg", "ruamel.yaml", "tomli", "internal-auth"]

    def test_poetry_table_is_still_read(self, tmp_path):
        deps = self._deps(tmp_path, textwrap.dedent("""\
            [tool.poetry]
            name = "shop-api"

            [tool.poetry.dependencies]
            python = "^3.12"
            httpx = {version = "^0.27", extras = ["http2"]}
        """))
        assert deps == ["python", "httpx"]

    def test_invalid_toml_falls_back_to_requirements(self, tmp_path):
        _write(tmp_path, "requirements.txt", "requests>=2.31\n")
        assert self._deps(tmp_path, '[project]\ndependencies = ["httpx"\n') == ["requests"]

    @pytest.mark.parametrize("project", [
        '[project]\nname = "a"\nname = "b"\n',  # duplicate key: not valid TOML
        '[project]\nname = "a"\ndynamic = ["dependencies"]\n',
    ], ids=["invalid-toml", "dynamic"])
    def test_optional_groups_do_not_hide_requirements(self, tmp_path, project):
        _write(tmp_path, "requirements.txt", "requests>=2.31\n")
        pyproject = project + '\n[project.optional-dependencies]\ndev = ["pytest"]\n'
        assert self._deps(tmp_path, pyproject) == ["requests"]

    @pytest.mark.parametrize("value", ["[" * 5000 + "]" * 5000, "9" * 5000], ids=["deep-nesting", "huge-integer"])
    def test_unparseable_values_do_not_abort_the_scan(self, tmp_path, value):
        _write(tmp_path, "requirements.txt", "requests>=2.31\n")
        assert self._deps(tmp_path, f"[tool.x]\ny = {value}\n") == ["requests"]


@pytest.mark.unit
class TestImportParsing:
    def test_python_from_import(self, tmp_path):
        root = _make_python_project(tmp_path)
        result = ProjectScanner().scan(root)
        import_pairs = {(e.source_path, e.target_path) for e in result.imports}
        # ingest.py imports from infrastructure.db and domain.models
        assert any(
            "ingest.py" in src and "db.py" in tgt
            for src, tgt in import_pairs
        )

    def test_deduplication(self, tmp_path):
        """Same import appearing twice should only produce one edge."""
        root = tmp_path / "proj"
        root.mkdir()
        _write(root, "pyproject.toml", "[project]\nname='p'\n")
        _write(root, "src/a.py", "from b import x\nfrom b import y\n")
        _write(root, "src/b.py", "x = 1\ny = 2")
        result = ProjectScanner().scan(root)
        pairs = [(e.source_path, e.target_path) for e in result.imports]
        # Should have at most one edge from a.py → b.py
        a_to_b = [(s, t) for s, t in pairs if "a.py" in s and "b.py" in t]
        assert len(a_to_b) <= 1


# ---------------------------------------------------------------------------
# Test edge detection
# ---------------------------------------------------------------------------

class TestTestEdgeDetection:
    def test_test_prefix_convention(self, tmp_path):
        root = _make_python_project(tmp_path)
        result = ProjectScanner().scan(root)
        test_pairs = {(e.test_path, e.source_path) for e in result.test_edges}
        # test_ingest.py → ingest.py somewhere in src
        assert any("test_ingest" in tp and "ingest.py" in sp for tp, sp in test_pairs)

    def test_test_prefix_db(self, tmp_path):
        root = _make_python_project(tmp_path)
        result = ProjectScanner().scan(root)
        test_pairs = {(e.test_path, e.source_path) for e in result.test_edges}
        assert any("test_db" in tp and "db.py" in sp for tp, sp in test_pairs)


# ---------------------------------------------------------------------------
# Endpoint detection
# ---------------------------------------------------------------------------
def _scan_java(tmp_path: Path, source: str):
    root = tmp_path / "javaproj"
    root.mkdir()
    _write(root, "pom.xml", "<project/>")
    _write(root, "src/Controller.java", source)
    return ProjectScanner().scan(root)


class TestEndpointDetection:
    def test_fastapi_routes(self, tmp_path):
        root = _make_python_project(tmp_path)
        result = ProjectScanner().scan(root)
        ep_names = {ep.name for ep in result.endpoints}
        assert "GET /health" in ep_names
        assert "POST /ingest" in ep_names

    def test_mcp_tool_detection(self, tmp_path):
        root = tmp_path / "mcp_proj"
        root.mkdir()
        _write(root, "pyproject.toml", "[project]\nname='p'\n")
        _write(root, "src/tool.py", textwrap.dedent("""\
            class MyTool(BaseTextTool):
                name = "my_tool"
                description = "A tool"
        """))
        result = ProjectScanner().scan(root)
        ep_names = {ep.name for ep in result.endpoints}
        assert "my_tool" in ep_names

    def test_endpoint_kind(self, tmp_path):
        root = _make_python_project(tmp_path)
        result = ProjectScanner().scan(root)
        http_eps = [ep for ep in result.endpoints if ep.kind == "http_route"]
        assert len(http_eps) >= 2

    def test_spring_get_and_post_on_one_path_are_two_endpoints(self, tmp_path):
        result = _scan_java(tmp_path, textwrap.dedent("""\
            @RestController
            public class C {
                @GetMapping("/x")
                public String get() { return ""; }

                @PostMapping("/x")
                public String post() { return ""; }
            }
        """))
        names = [ep.name for ep in result.endpoints if ep.kind == "http_route"]
        assert sorted(names) == ["GET /x", "POST /x"]

    def test_spring_value_and_path_attributes(self, tmp_path):
        source = textwrap.dedent("""\
            @GetMapping(value = "/v")
            public String a() { return ""; }

            @GetMapping(path = "/p")
            public String b() { return ""; }
        """)
        names = {ep.name for ep in _scan_java(tmp_path, source).endpoints}
        assert names == {"GET /v", "GET /p"}

    def test_spring_request_mapping_method_before_and_after_path(self, tmp_path):
        source = textwrap.dedent("""\
            @RequestMapping(method = RequestMethod.GET, value = "/before")
            public String a() { return ""; }

            @RequestMapping(value = "/after", method = RequestMethod.POST)
            public String b() { return ""; }
        """)
        names = {ep.name for ep in _scan_java(tmp_path, source).endpoints}
        assert names == {"GET /before", "POST /after"}

    def test_spring_request_mapping_mixed_method_list(self, tmp_path):
        source = '@RequestMapping(path = "/m", method = {RequestMethod.GET, POST})\n'
        names = {ep.name for ep in _scan_java(tmp_path, source).endpoints}
        assert names == {"GET /m", "POST /m"}

    def test_spring_request_mapping_without_method_keeps_bare_path(self, tmp_path):
        source = '@RequestMapping("/api")\npublic class C {}\n'
        names = {ep.name for ep in _scan_java(tmp_path, source).endpoints}
        assert names == {"/api"}

    def test_spring_multiline_annotation(self, tmp_path):
        source = textwrap.dedent("""\
            @RequestMapping(
                value = "/multi",
                method = RequestMethod.PUT
            )
            public void f() {}
        """)
        names = {ep.name for ep in _scan_java(tmp_path, source).endpoints}
        assert names == {"PUT /multi"}

    def test_spring_produces_and_name_are_not_taken_as_path(self, tmp_path):
        source = textwrap.dedent("""\
            @GetMapping(produces = "application/json")
            public String none() { return ""; }

            @GetMapping(produces = "application/json", path = "/json")
            public String ok() { return ""; }

            @RequestMapping(name = "n", path = "/x")
            public String named() { return ""; }
        """)
        names = [ep.name for ep in _scan_java(tmp_path, source).endpoints]
        assert names == ["GET /json", "/x"]

    def test_spring_path_containing_parentheses_is_not_truncated(self, tmp_path):
        source = '@GetMapping("/{id:(a|b)}")\npublic class C {}\n'
        names = [ep.name for ep in _scan_java(tmp_path, source).endpoints]
        assert names == ["GET /{id:(a|b)}"]

    def test_spring_request_mapping_path_containing_parentheses(self, tmp_path):
        source = (
            '@RequestMapping(value = "/{id:(a|b)}", method = RequestMethod.POST)\n'
            'public class C {}\n'
        )
        names = [ep.name for ep in _scan_java(tmp_path, source).endpoints]
        assert names == ["POST /{id:(a|b)}"]

    def test_spring_path_with_escaped_backslash_is_read_unchanged(self, tmp_path):
        # Java source text: @GetMapping("/{n:\\d+}") — two backslashes in the literal.
        source = r'@GetMapping("/{n:\\d+}")' + "\npublic class C {}\n"
        names = [ep.name for ep in _scan_java(tmp_path, source).endpoints]
        assert names == [r"GET /{n:\\d+}"]

    def test_spring_annotation_text_inside_another_mapping_adds_no_endpoint(self, tmp_path):
        source = '@GetMapping(value = "/a", name = "@PostMapping(x)")\npublic class C {}\n'
        names = [ep.name for ep in _scan_java(tmp_path, source).endpoints]
        assert names == ["GET /a"]

    def test_unclosed_spring_annotation_scans_in_linear_time(self, tmp_path):
        root = tmp_path / "javaproj"
        root.mkdir()
        # One long unclosed annotation, then many unclosed starts (quadratic without a cap).
        source = '@RequestMapping(' + 'value = "/x", ' * 1500 + "@GetMapping(" * 30_000
        assert len(source) > 20_000
        _write(root, "src/Controller.java", source)
        files = [FileEntry(rel_path="src/Controller.java", role="file", description="")]
        start = time.perf_counter()
        endpoints = _detect_endpoints(root, files, "java")
        assert time.perf_counter() - start < 5.0
        assert endpoints == []

    @pytest.mark.parametrize("source", [
        '@GetMapping("' * 100_000,
        '@GetMapping("a"' * 100_000,
        '@GetMapping(' + '"a"' * 200_000,
    ], ids=["unterminated-string", "unterminated-argument", "quoted-arguments"])
    def test_hostile_spring_annotation_input_scans_in_linear_time(self, tmp_path, source):
        root = tmp_path / "javaproj"
        root.mkdir()
        _write(root, "src/Controller.java", source)
        files = [FileEntry(rel_path="src/Controller.java", role="file", description="")]
        start = time.perf_counter()
        endpoints = _detect_endpoints(root, files, "java")
        assert time.perf_counter() - start < 5.0
        assert endpoints == []


# ---------------------------------------------------------------------------
# Cross-project refs
# ---------------------------------------------------------------------------

class TestCrossProjectRefs:
    def test_env_port_detection(self, tmp_path):
        # Create two sibling project dirs
        projects = tmp_path / "projects"
        projects.mkdir()
        proj_a = projects / "cth.mcp.memory"
        proj_a.mkdir()
        _write(proj_a, "pyproject.toml", "[project]\nname='cth.mcp.memory'\n")
        # A real .env is secret-named and omitted by the unified selection; .env.example is not.
        _write(proj_a, ".env.example", "SCHEDULER_URL=http://localhost:8082\n")

        # Create sibling so scanner can find it
        proj_b = projects / "cth.mcp.scheduler"
        proj_b.mkdir()
        _write(proj_b, "pyproject.toml", "[project]\nname='cth.mcp.scheduler'\n")

        # _KNOWN_PORTS is empty by default: a port-to-project guess that ships with the
        # package is wrong for everyone but the machine it was written on. With the mapping
        # configured, the same scan attributes the reference.
        from menhir.infrastructure import project_scanner as scanner_module

        result = ProjectScanner().scan(proj_a)
        assert {r.target_project for r in result.cross_project_refs} == set()

        original = dict(scanner_module._KNOWN_PORTS)
        scanner_module._KNOWN_PORTS["8082"] = "cth.mcp.scheduler"
        try:
            result = ProjectScanner().scan(proj_a)
            ref_targets = {r.target_project for r in result.cross_project_refs}
            assert "cth.mcp.scheduler" in ref_targets
        finally:
            scanner_module._KNOWN_PORTS.clear()
            scanner_module._KNOWN_PORTS.update(original)


# ---------------------------------------------------------------------------
# Description parsing
# ---------------------------------------------------------------------------

class TestDescriptionParsing:
    def test_first_paragraph(self):
        text = "# Title\n\nThis is the first paragraph.\n\n## Section\nMore text."
        assert _first_paragraph(text) == "This is the first paragraph."

    def test_first_paragraph_multiline(self):
        text = "# Title\n\nLine one.\nLine two.\n\n## Other"
        assert _first_paragraph(text) == "Line one. Line two."

    def test_first_paragraph_empty(self):
        assert _first_paragraph("") == ""

    def test_agent_readme_preferred(self, tmp_path):
        root = tmp_path / "proj"
        root.mkdir()
        _write(root, "pyproject.toml", "[project]\nname='p'\n")
        _write(root, ".agent/README.md", "# Agent\n\nAgent description.\n")
        _write(root, "CLAUDE.md", "# Claude\n\nClaude description.\n")
        result = ProjectScanner().scan(root)
        assert "agent description" in result.description.lower()

    def test_root_readme_is_the_last_description_fallback(self, tmp_path):
        """A root README.md paragraph is the project's own words, so it grounds the description
        when no orientation doc exists (Beacon provider F2)."""
        root = tmp_path / "proj"
        root.mkdir()
        _write(root, "pyproject.toml", "[project]\nname='p'\n")
        _write(root, "README.md", "# Proj\n\nA root readme.\n")
        assert ProjectScanner().scan(root).description == "A root readme."

    def test_no_description_source_means_no_description(self, tmp_path):
        """With nothing to read the scanner reports "", never a placeholder, so writers and
        Beacon evidence can tell a grounded description from a placeholder (PR #125 F4)."""
        root = tmp_path / "proj"
        root.mkdir()
        _write(root, "pyproject.toml", "[project]\nname='p'\n")
        _write(root, "README.md", "# Proj\n")
        assert ProjectScanner().scan(root).description == ""

    def test_utf8_description_is_not_mojibake_under_any_locale(self, tmp_path):
        """UTF-8 docs must decode as UTF-8, not as the platform's locale codec.

        Reads without an explicit ``encoding=`` fall back to
        ``locale.getpreferredencoding()`` — cp1252 on Windows — so an em-dash
        (U+2014, bytes ``E2 80 94``) silently decoded as ``a-EUR"`` and was written
        into the graph. This pins the bytes, not the platform default.
        """
        root = tmp_path / "proj"
        root.mkdir()
        _write(root, "pyproject.toml", "[project]\nname='p'\n")
        readme = root / ".agent" / "README.md"
        readme.parent.mkdir(parents=True, exist_ok=True)
        readme.write_bytes("# Agent\n\nRoute by task — do not preload.\n".encode("utf-8"))

        result = ProjectScanner().scan(root)

        assert "—" in result.description
        assert "â" not in result.description  # no cp1252 mojibake lead byte

    def test_bom_is_stripped_from_description(self, tmp_path):
        """A UTF-8 BOM must not leak into the stored description as U+FEFF."""
        root = tmp_path / "proj"
        root.mkdir()
        _write(root, "pyproject.toml", "[project]\nname='p'\n")
        readme = root / ".agent" / "README.md"
        readme.parent.mkdir(parents=True, exist_ok=True)
        readme.write_bytes(b"\xef\xbb\xbf" + b"# Agent\n\nBOM-prefixed description.\n")

        result = ProjectScanner().scan(root)

        assert "﻿" not in result.description
        assert result.description.startswith("BOM-prefixed description")


# ---------------------------------------------------------------------------
# Eligibility, capping, and coverage accounting
# ---------------------------------------------------------------------------

@pytest.mark.unit
class TestEligibility:
    """The deny-list is an ordered precedence: preserve wins over extension exclusion."""

    @pytest.mark.parametrize("rel_path", [
        "CLAUDE.md",                 # config by name — must survive the .md rule
        "requirements.txt",          # parsed by _parse_dependencies — must survive .txt
        "requirements-dev.txt",
        "constraints.txt",
        "uv.lock",                   # lockfile — must survive any .lock rule
        "package-lock.json",
    ])
    def test_structural_manifests_survive_extension_exclusions(self, rel_path):
        role = _classify_file_role(rel_path)
        assert is_eligible_file(rel_path, role) is True

    @pytest.mark.parametrize("rel_path", [
        # .agent/README.md was REMOVED 2026-09-17 (A0, Beacon v2 design): the bounded
        # agent-orientation doc set is now indexed as document-role entities and its
        # True-eligibility is pinned by tests/test_scanner_agent_docs.py.
        "docs/guide.rst", "notes.txt", "server.log",
        "assets/logo.png", "data/cache.sqlite3", "dist/wheel.whl",
    ])
    def test_documentation_and_binaries_excluded(self, rel_path):
        assert is_eligible_file(rel_path, _classify_file_role(rel_path)) is False

    @pytest.mark.parametrize("rel_path", [
        "src/app/templates/index.html",   # explorer templates
        "src/app/static/site.css",
        "deploy/build.sh",
        "scripts/run.ps1",
        "db/schema.sql",                  # languages absent from _CODE_EXTENSIONS
        "ui/Widget.vue", "ui/Card.svelte", "svc/Main.cs", "lib/thing.rb", "web/index.php",
    ])
    def test_structural_non_python_files_are_eligible(self, rel_path):
        """Regression: an allowlist predicate would have dropped every one of these."""
        assert is_eligible_file(rel_path, _classify_file_role(rel_path)) is True


@pytest.mark.unit
class TestCapPriority:
    def test_source_outranks_tests_when_cap_binds(self):
        files = (
            [FileEntry(rel_path=f"src/mod{i}.py", role="file", description="") for i in range(5)]
            + [FileEntry(rel_path=f"tests/test_mod{i}.py", role="test", description="") for i in range(5)]
        )
        kept = _cap_files(list(files), 5)
        assert {f.role for f in kept} == {"file"}, "tests must not displace source"

    def test_entrypoints_survive_first(self):
        files = (
            [FileEntry(rel_path=f"src/mod{i}.py", role="file", description="") for i in range(5)]
            + [FileEntry(rel_path="main.py", role="entrypoint", description="")]
        )
        kept = _cap_files(list(files), 1)
        assert kept[0].role == "entrypoint"

    def test_no_is_code_demotion_for_unlisted_languages(self):
        """SQL/Vue/etc. previously sorted below tests via `is_code`; they must not now."""
        files = [
            FileEntry(rel_path="db/schema.sql", role="file", description=""),
            FileEntry(rel_path="tests/test_a.py", role="test", description=""),
        ]
        kept = _cap_files(list(files), 1)
        assert kept[0].rel_path == "db/schema.sql"


    def test_data_files_are_dropped_before_tests(self):
        """#1487: 328 JSON records under `.agent/` kept their place while 1,193 tests lost theirs."""
        files = [
            FileEntry(rel_path=rel, role=_classify_file_role(rel), description="")
            for rel in (
                ".agent/audit/units/a.json", "tests/data/fixture.jsonl", "a/b/c/rows.csv",
                "tests/deep/er/test_a.py", "src/pkg/mod.py",
            )
        ]
        kept = _cap_files(files, 2)
        assert {f.rel_path for f in kept} == {"tests/deep/er/test_a.py", "src/pkg/mod.py"}

    @pytest.mark.parametrize("rel_path", [
        "apps/web/ui/package.json", "apps/web/ui/package-lock.json", "config.json",
    ])
    def test_manifests_and_root_config_are_not_data(self, rel_path):
        files = [
            FileEntry(rel_path=rel, role=_classify_file_role(rel), description="")
            for rel in ("tests/test_a.py", rel_path)
        ]
        assert _cap_files(files, 1)[0].rel_path == rel_path

    def test_local_cap_covers_gln_without_expanding_remote_uploads(self, monkeypatch):
        from menhir.infrastructure.project_scanner import _file_cap
        from menhir.infrastructure.project_scanner_core import REMOTE_MAX_KEY_FILES

        monkeypatch.delenv("MENHIR_STRUCTURE_MAX_FILES", raising=False)
        assert _file_cap(None) == _MAX_KEY_FILES == 150_000
        assert _file_cap(REMOTE_MAX_KEY_FILES) == 5_000
        assert _file_cap(200_000) == 150_000
        monkeypatch.setenv("MENHIR_STRUCTURE_MAX_FILES", "100000")
        assert _file_cap(None) == 100_000
        assert _file_cap(REMOTE_MAX_KEY_FILES) == 5_000


@pytest.mark.unit
class TestCoverageAccounting:
    def test_counts_and_partial_flag_on_full_scan(self, tmp_path):
        root = _make_python_project(tmp_path)
        _write(root, "README.md", "# docs\n\nExcluded by the deny-list.\n")

        result = ProjectScanner().scan(root)

        assert result.files_discovered >= result.files_eligible >= result.files_indexed
        assert result.files_indexed == len(result.files)
        assert result.partial_index is False, "small project must not report partial"

    def test_partial_index_true_when_cap_binds(self, tmp_path, monkeypatch):
        root = _make_python_project(tmp_path)
        for i in range(20):
            _write(root, f"src/myproject/gen{i}.py", "x = 1\n")
        monkeypatch.setattr(
            "menhir.infrastructure.project_scanner._MAX_KEY_FILES", 5
        )

        result = ProjectScanner().scan(root)

        assert result.files_indexed == 5
        assert result.files_eligible > 5
        assert result.partial_index is True

    def test_the_environment_lowers_the_cap(self, tmp_path, monkeypatch):
        root = _make_python_project(tmp_path)
        for i in range(20):
            _write(root, f"src/myproject/gen{i}.py", "x = 1\n")
        monkeypatch.setenv("MENHIR_STRUCTURE_MAX_FILES", "5")

        result = ProjectScanner().scan(root)

        assert result.files_indexed == 5
        assert result.partial_index is True

    def test_the_environment_cannot_raise_the_cap(self, tmp_path, monkeypatch):
        root = _make_python_project(tmp_path)
        for i in range(20):
            _write(root, f"src/myproject/gen{i}.py", "x = 1\n")
        monkeypatch.setattr("menhir.infrastructure.project_scanner._MAX_KEY_FILES", 5)
        monkeypatch.setenv("MENHIR_STRUCTURE_MAX_FILES", "1000")

        assert ProjectScanner().scan(root).files_indexed == 5
        # Nor raise a caller's lower limit.
        monkeypatch.setenv("MENHIR_STRUCTURE_MAX_FILES", "4")
        assert ProjectScanner().scan(root, max_files=3).files_indexed == 3

    @pytest.mark.parametrize("raw", ["", "  ", "0", "-3", "ten", "2.5", "1_000", "+5", "\u0665"])
    def test_an_empty_or_bad_value_keeps_the_cap(self, raw, tmp_path, monkeypatch, caplog):
        root = _make_python_project(tmp_path)
        for i in range(20):
            _write(root, f"src/myproject/gen{i}.py", "x = 1\n")
        monkeypatch.setattr("menhir.infrastructure.project_scanner._warned_values", set())
        monkeypatch.setenv("MENHIR_STRUCTURE_MAX_FILES", raw)

        with caplog.at_level("WARNING", logger="menhir.infrastructure.project_scanner"):
            result = ProjectScanner().scan(root)

        assert result.partial_index is False
        warned = any("MENHIR_STRUCTURE_MAX_FILES" in r.getMessage() for r in caplog.records)
        assert warned is bool(raw.strip())

    def test_a_bad_value_warns_once(self, tmp_path, monkeypatch, caplog):
        root = _make_python_project(tmp_path)
        monkeypatch.setattr("menhir.infrastructure.project_scanner._warned_values", set())
        monkeypatch.setenv("MENHIR_STRUCTURE_MAX_FILES", "ten")

        with caplog.at_level("WARNING", logger="menhir.infrastructure.project_scanner"):
            ProjectScanner().scan(root)
            ProjectScanner().scan(root)

        assert sum("MENHIR_STRUCTURE_MAX_FILES" in r.getMessage() for r in caplog.records) == 1

    def test_changing_the_lowered_cap_changes_the_fingerprint(self, tmp_path, monkeypatch):
        root = _make_python_project(tmp_path)
        full = ProjectScanner().scan(root).scan_fingerprint
        monkeypatch.setenv("MENHIR_STRUCTURE_MAX_FILES", "5000")
        lowered = ProjectScanner().scan(root).scan_fingerprint
        monkeypatch.setenv("MENHIR_STRUCTURE_MAX_FILES", "4000")
        lower_still = ProjectScanner().scan(root).scan_fingerprint
        monkeypatch.delenv("MENHIR_STRUCTURE_MAX_FILES")

        assert len({full, lowered, lower_still}) == 3
        assert ProjectScanner().scan(root).scan_fingerprint == full

    def test_documentation_excluded_from_eligible_count(self, tmp_path):
        root = _make_python_project(tmp_path)
        _write(root, "docs/a.md", "a")
        _write(root, "docs/b.md", "b")

        result = ProjectScanner().scan(root)

        indexed = {f.rel_path for f in result.files}
        assert "docs/a.md" not in indexed and "docs/b.md" not in indexed
        assert result.files_discovered > result.files_eligible


@pytest.mark.unit
class TestScannerSchemaVersionInFingerprint:
    def test_schema_version_change_invalidates_fingerprint(self, tmp_path, monkeypatch):
        """Without this, a rules change leaves every existing graph truncated forever:
        the path+mtime hash is unchanged, so ingest skips the project as 'unchanged'."""
        root = _make_python_project(tmp_path)
        before = ProjectScanner().scan(root).scan_fingerprint

        monkeypatch.setattr(
            "menhir.infrastructure.project_scanner.SCANNER_SCHEMA_VERSION",
            SCANNER_SCHEMA_VERSION + 1,
        )
        after = ProjectScanner().scan(root).scan_fingerprint

        assert before != after

    def test_fingerprint_stable_when_nothing_changes(self, tmp_path):
        root = _make_python_project(tmp_path)
        assert ProjectScanner().scan(root).scan_fingerprint == (
            ProjectScanner().scan(root).scan_fingerprint
        )


@pytest.mark.unit
class TestGitignoreAnchoredPatterns:
    """Root-anchored patterns (`/build/`) are standard gitignore syntax.

    Only the TRAILING slash was stripped, so a leading one survived into fnmatch and could
    never match a repo-relative path — the pattern was silently a no-op. Found when adding
    `/fb_profile/` and friends to the workspace .gitignore had zero effect on the scan: git
    honored them, menhir did not.
    """

    def test_anchored_directory_pattern_is_honored(self, tmp_path):
        root = _make_python_project(tmp_path)
        _write(root, ".gitignore", "/junk/\n")
        _write(root, "junk/a.py", "x = 1\n")

        indexed = {f.rel_path for f in ProjectScanner().scan(root).files}

        assert "junk/a.py" not in indexed

    def test_anchored_file_pattern_with_spaces_is_honored(self, tmp_path):
        root = _make_python_project(tmp_path)
        _write(root, ".gitignore", "/Local State\n")
        _write(root, "Local State", "{}")

        indexed = {f.rel_path for f in ProjectScanner().scan(root).files}

        assert "Local State" not in indexed

    def test_anchored_pattern_does_not_match_at_depth(self, tmp_path):
        """`/Default/` must ignore the ROOT one only — anchoring is the whole point."""
        root = _make_python_project(tmp_path)
        _write(root, ".gitignore", "/Default/\n")
        _write(root, "Default/junk.py", "x = 1\n")
        _write(root, "src/myproject/Default/real.py", "def f(): pass\n")

        indexed = {f.rel_path for f in ProjectScanner().scan(root).files}

        assert "Default/junk.py" not in indexed
        assert "src/myproject/Default/real.py" in indexed

    def test_unanchored_pattern_still_matches_at_any_depth(self, tmp_path):
        """Regression guard: the anchored branch must not break normal patterns."""
        root = _make_python_project(tmp_path)
        _write(root, ".gitignore", "secrets/\n")
        _write(root, "secrets/a.py", "x = 1\n")
        _write(root, "src/myproject/secrets/b.py", "x = 1\n")

        indexed = {f.rel_path for f in ProjectScanner().scan(root).files}

        assert "secrets/a.py" not in indexed
        assert "src/myproject/secrets/b.py" not in indexed


@pytest.mark.unit
class TestNestedRepoBoundary:
    """A git repository is the unit of ingestion, so nested repos are scan boundaries."""

    def test_nested_repo_is_not_descended_into(self, tmp_path):
        root = _make_python_project(tmp_path)
        _write(root, "vendor/sub/.git/HEAD", "ref: refs/heads/main\n")
        _write(root, "vendor/sub/lib.py", "def f(): pass\n")
        _write(root, "vendor/plain/lib.py", "def g(): pass\n")

        indexed = {f.rel_path for f in ProjectScanner().scan(root).files}

        assert "vendor/sub/lib.py" not in indexed, "nested repo must not be absorbed"
        assert "vendor/plain/lib.py" in indexed, "plain subdir must still be scanned"

    def test_git_as_a_file_also_marks_a_boundary(self, tmp_path):
        """Worktrees and submodules use a `.git` FILE, not a directory."""
        root = _make_python_project(tmp_path)
        (root / "wt").mkdir()
        (root / "wt" / ".git").write_text("gitdir: ../.git/worktrees/wt\n")
        _write(root, "wt/lib.py", "def f(): pass\n")

        indexed = {f.rel_path for f in ProjectScanner().scan(root).files}

        assert "wt/lib.py" not in indexed

    def test_nested_repos_are_recorded_not_discarded(self, tmp_path):
        """Skipping is right for files; the containment itself is a true structural fact."""
        root = _make_python_project(tmp_path)
        _write(root, "sub-a/.git/HEAD", "ref: refs/heads/main\n")
        _write(root, "sub-a/lib.py", "def f(): pass\n")
        _write(root, "sub-b/.git/HEAD", "ref: refs/heads/main\n")

        result = ProjectScanner().scan(root)

        assert [r.name for r in result.nested_repos] == ["sub-a", "sub-b"]
        assert [r.rel_path for r in result.nested_repos] == ["sub-a", "sub-b"]
        assert not any(f.rel_path.startswith("sub-a/") for f in result.files)

    def test_no_nested_repos_recorded_for_a_plain_project(self, tmp_path):
        root = _make_python_project(tmp_path)
        assert ProjectScanner().scan(root).nested_repos == []

    def test_scanning_a_repo_directly_still_works(self, tmp_path):
        """The root's own `.git` must not make the scan boundary-out immediately."""
        root = _make_python_project(tmp_path)
        # A real repository: an unreadable fake .git now refuses the scan (git mode, no guessing).
        subprocess.run(["git", "init", "-q"], cwd=root, check=True, capture_output=True)

        result = ProjectScanner().scan(root)

        assert any(f.rel_path.endswith("services/ingest.py") for f in result.files)


@pytest.mark.unit
class TestRootOnlyArtifactDirs:
    def test_root_level_artifact_dirs_are_pruned(self, tmp_path):
        root = _make_python_project(tmp_path)
        _write(root, "logs/run.py", "x = 1\n")
        _write(root, "results/out.py", "x = 1\n")

        indexed = {f.rel_path for f in ProjectScanner().scan(root).files}

        assert "logs/run.py" not in indexed
        assert "results/out.py" not in indexed

    def test_nested_package_dirs_with_generic_names_survive(self, tmp_path):
        """`_ALWAYS_SKIP_DIRS` matches by basename, so a global rule would delete these."""
        root = _make_python_project(tmp_path)
        _write(root, "src/myproject/logs/writer.py", "def w(): pass\n")
        _write(root, "src/myproject/results/model.py", "class M: pass\n")

        indexed = {f.rel_path for f in ProjectScanner().scan(root).files}

        assert "src/myproject/logs/writer.py" in indexed
        assert "src/myproject/results/model.py" in indexed


@pytest.mark.parametrize("size", [200, 207, 256])
def test_python_threshold_keeps_all_definitions_and_callers(tmp_path: Path, size: int) -> None:
    functions = "".join(f"def f{i}(): pass\n" for i in range(size))
    (tmp_path / "api.py").write_text(functions + "constant = 1\n")
    (tmp_path / "client.py").write_text(f"from api import f{size-1}\ndef use(): f{size-1}()\n")
    scan = ProjectScanner().scan(tmp_path)
    assert not scan.truncated_symbol_files
    assert len(scan.symbols) == size + 1
    assert any(e.callee_path == f"api.py::f{size-1}" for e in scan.call_edges)


def test_python_class_crossing_threshold_marks_only_omissions(tmp_path: Path, caplog) -> None:
    path = tmp_path / "protocol.py"
    body = "class Protocol:\n" + "".join(f"    def m{i}(self): pass\n" for i in range(260))
    path.write_text(body + "default = 0\n")
    scanner = ProjectScanner()
    complete = scanner.scan(tmp_path)
    assert len(complete.symbols) == 261
    assert not complete.truncated_symbol_files
    path.write_text(body + textwrap.dedent("""\
        def tail(): pass
        async def other(): pass
        class More:
            value = 1
            def method(self): pass
            async def async_method(self): pass
            class Nested: pass
    """))
    limited = scanner.scan(tmp_path)
    assert len(limited.symbols) == 261
    assert limited.truncated_symbol_files == ["protocol.py"]
    assert "indexed 261 of 266 definitions, omitted 5" in caplog.text
    path.write_text(body)
    refreshed = scanner.scan(tmp_path)
    assert not refreshed.truncated_symbol_files
    assert len(refreshed.symbols) == 261


def test_the_symbol_cap_keeps_every_test_link(tmp_path: Path, monkeypatch) -> None:
    """#1487: tests lose their functions first, never their node, imports or test links."""
    for name in ("alpha", "beta", "gamma"):
        (tmp_path / f"{name}.py").write_text(f"def {name}_one(): pass\ndef {name}_two(): pass\n")
        (tmp_path / f"test_{name}.py").write_text(
            f"from {name} import {name}_one\ndef test_{name}(): {name}_one()\n"
        )
    monkeypatch.setattr("menhir.infrastructure.project_scanner._MAX_SYMBOLS", 7)

    scan = ProjectScanner().scan(tmp_path)

    assert len(scan.files) == 6 and not scan.partial_index
    assert {(e.test_path, e.source_path) for e in scan.test_edges} == {
        (f"test_{name}.py", f"{name}.py") for name in ("alpha", "beta", "gamma")
    }
    assert len(scan.imports) == 3
    # 6 source symbols, then the first test by path; the choice must not follow walk order.
    assert {s.file_path for s in scan.symbols} == {"alpha.py", "beta.py", "gamma.py", "test_alpha.py"}
    assert scan.truncated_symbol_files == ["test_beta.py", "test_gamma.py"]
    assert {c.caller_path.split("::")[0] for c in scan.call_edges} == {"test_alpha.py"}
