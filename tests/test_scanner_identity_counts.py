"""Compare source declarations to the keys used for graph publication."""

from menhir.infrastructure.project_scanner import ProjectScanner, identity_counts
from menhir.infrastructure.structure_queries_core import _symbol_path


def test_redefinitions_keep_lines_and_share_one_writer_key(tmp_path):
    path = tmp_path / "example.py"
    path.write_text("class _Clients: pass\nclass _Clients: pass\n")
    scanner = ProjectScanner()
    first = scanner.scan(tmp_path)
    again = scanner.scan(tmp_path)
    assert first.scan_fingerprint == again.scan_fingerprint
    assert first.symbols == again.symbols
    assert [s.line_no for s in first.symbols] == [1, 2]
    assert {_symbol_path(s) for s in first.symbols} == {"example.py::_Clients"}
    assert identity_counts(first)["unique_symbol_paths"] == 1


def test_mcp_names_are_literal_class_attributes(tmp_path):
    path = tmp_path / "example.py"
    path.write_text("""
# class Fake(BaseTextTool) or class Other(BaseJsonTool) with name = "..."
example = 'class Fake(BaseTextTool): name = "example"'
@mcp.tool(name="...")
def placeholder(): pass
class Template(BaseJsonTool):
    name = "..."
class Missing(BaseTextTool):
    other_name = "unrelated"
    def run(self):
        name = "local"
class Real(BaseTextTool):
    name: str = "real"
class Alias(BaseJsonTool):
    name = "real"
""")
    scanner = ProjectScanner()
    first = scanner.scan(tmp_path)
    assert [ep.name for ep in first.endpoints] == ["real", "real"]
    assert identity_counts(first)["unique_endpoint_paths"] == 1
    assert first.endpoints == scanner.scan(tmp_path).endpoints
    path.write_text("# class Example(BaseTextTool) with name = 'removed'\n")
    assert scanner.scan(tmp_path).endpoints == []
